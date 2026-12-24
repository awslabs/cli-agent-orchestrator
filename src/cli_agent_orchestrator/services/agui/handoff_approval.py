"""Human-in-the-loop approval stack for agent handoff and permission prompts.

Components:
- ``classify_reason``: total, deterministic classifier that maps provider + raw
  prompt text to a structured ``namespace:local_name`` reason string.
- ``ApprovalDecision``: enum of possible user decisions.
- ``Interrupt``: frozen record of a pending (or resolved) approval request.
- ``AgentHandoffWithApproval``: L2 construct managing the full interrupt lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol

from cli_agent_orchestrator.services.agui.base import AguiConstruct, UiEmitter
from cli_agent_orchestrator.utils.text import plain_screen_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Provider pattern imports (re-use existing detection patterns)
# ---------------------------------------------------------------------------

from cli_agent_orchestrator.providers.claude_code import (
    BYPASS_PROMPT_PATTERN as CLAUDE_BYPASS_PATTERN,
)
from cli_agent_orchestrator.providers.claude_code import (
    MODEL_UPGRADE_PROMPT_PATTERN as CLAUDE_MODEL_UPGRADE_PATTERN,
)
from cli_agent_orchestrator.providers.claude_code import (
    PLAN_APPROVE_KEEP_MODE_OPTION as CLAUDE_PLAN_KEEP_MODE_OPTION,
)
from cli_agent_orchestrator.providers.claude_code import (
    TRUST_PROMPT_PATTERN as CLAUDE_TRUST_PATTERN,
)
from cli_agent_orchestrator.providers.claude_code import (
    WAITING_USER_ANSWER_PATTERN as CLAUDE_WAITING_PATTERN,
)
from cli_agent_orchestrator.providers.claude_code import (
    cursor_option_text as claude_cursor_option_text,
)
from cli_agent_orchestrator.providers.claude_code import find_plan_dialog as find_claude_plan_dialog
from cli_agent_orchestrator.providers.claude_code import (
    footer_matches_legacy_pattern as claude_footer_matches_legacy_pattern,
)
from cli_agent_orchestrator.providers.claude_code import (
    footer_waiting_on_screen as claude_footer_waiting_on_screen,
)
from cli_agent_orchestrator.providers.claude_code import (
    trust_cursor_on_trust_row as claude_trust_cursor_on_trust_row,
)
from cli_agent_orchestrator.providers.claude_code import (
    trust_dialog_on_screen as claude_trust_dialog_on_screen,
)
from cli_agent_orchestrator.providers.claude_code import (
    trust_dialog_shape_in_capture as claude_trust_dialog_shape_in_capture,
)
from cli_agent_orchestrator.providers.codex import TRUST_PROMPT_PATTERN as CODEX_TRUST_PATTERN
from cli_agent_orchestrator.providers.codex import TRUST_PROMPT_PATTERN_V2 as CODEX_TRUST_PATTERN_V2
from cli_agent_orchestrator.providers.codex import TRUST_PROMPT_PATTERN_V3 as CODEX_TRUST_PATTERN_V3
from cli_agent_orchestrator.providers.codex import WAITING_PROMPT_PATTERN as CODEX_WAITING_PATTERN
from cli_agent_orchestrator.providers.kiro_cli import TUI_PERMISSION_PATTERN as KIRO_TUI_PATTERN
from cli_agent_orchestrator.providers.kiro_cli import (
    has_single_line_permission_prompt as kiro_has_legacy_permission_prompt,
)

# The legacy Kiro permission prompt ("Allow this action? ... [y/n/t]:") is found
# with the provider's own linear scan. This classifier used to keep a copy of
# the provider's six-gap regex, which backtracked polynomially (CWE-1333). The
# copy ran without re.DOTALL, so the whole prompt had to sit on one line; the
# scan is applied the same way.


# ---------------------------------------------------------------------------
# classify_reason: total, deterministic, NEVER raises
# ---------------------------------------------------------------------------

# Namespace map: provider name -> namespace segment.
_NAMESPACE_MAP: Dict[str, str] = {
    "kiro_cli": "kiro",
    "claude_code": "claude-code",
    "codex": "codex",
}


def _to_kebab(name: str) -> str:
    """Convert a provider name to kebab-case namespace (lowercase, hyphens)."""
    # Replace underscores with hyphens, strip non-alphanumeric/hyphen chars.
    result = re.sub(r"[^a-z0-9-]", "-", name.lower().replace("_", "-"))
    # Collapse multiple hyphens.
    result = re.sub(r"-+", "-", result).strip("-")
    return result or "unknown"


def classify_reason(provider: str, raw_prompt: str) -> str:
    """Classify a provider waiting prompt into a structured reason string.

    Returns ``namespace:local_name`` where:
    - namespace matches ``^[a-z0-9-]+$``
    - local_name matches ``^[a-z0-9_]+$``
    - NEVER returns ``core:*`` (reserved by ag-ui)

    This function is total and deterministic: it never raises for any input.
    """
    try:
        # Determine namespace
        namespace = _NAMESPACE_MAP.get(provider, _to_kebab(provider))
        # Safety: never produce "core" namespace
        if namespace == "core":
            namespace = "provider-core"

        # Per-provider classification
        local_name = _classify_local(provider, raw_prompt)
        return f"{namespace}:{local_name}"
    except Exception:  # pragma: no cover - total-function safety net
        # Total: absorb any unexpected error
        namespace = _NAMESPACE_MAP.get(provider, _to_kebab(provider)) if provider else "unknown"
        if namespace == "core":
            namespace = "provider-core"
        return f"{namespace}:unknown_prompt"


def _plain_text(raw: str) -> str:
    """Reduce raw terminal output to the text a screen would show on each line.

    ``ApprovalBridge`` passes the rendered screen rows when a pyte screen
    exists, and the tail of the raw pipe-pane buffer only as a fallback (no
    screen, pyte status off, or a render failure). This cleaner exists for that
    fallback. Claude Code's Ink renderer draws the gap between words as a
    cursor move, so the raw footer arrives as "Tab\\x1b[22Gto amend" where the
    screen shows "Tab to amend".

    This is ``utils.text.plain_screen_text``, which ``claude_code.get_status`` also uses
    on the same buffer for its dialog search, so the two read one stream the same way: CSI and
    OSC sequences are removed, a cursor move to column > 1 or forward becomes a
    space, and a move to column 1 (row moves such as ``ESC[12;1H``, CUU, CNL,
    CHA 1) or a carriage return starts a new line, so words on two rows are not
    joined into one footer. CUD (ESC[nB) and cursor home (ESC[H) also start a
    new line; the shared helper turns them into newlines before the cleaner runs.
    Runs of spaces then collapse to one, so a real space next to a cursor move
    ("Tab \\x1b[1Cto") still reads as a single gap.
    Other escapes (ESC 7, ESC ( B) lose only the ESC byte; the characters after it stay.

    Limits of the raw fallback path (this is not a renderer): it misses a
    cursor move that skips unchanged non-blank cells (see #1536), a cursor
    position to a column > 1 (``ESC[12;5H`` is removed with no gap, so
    "a\\x1b[12;5Hb" reads "ab", even when it moves to another row), and a
    footer outside the last 1024 characters that the bridge passes.
    """
    # Known limit of the raw fallback only (#1536): a skipped cell that Ink left
    # unchanged and non-blank is not in the stream, so "Tab\x1b[22Gt\x1b[24G amend"
    # reads "Tab t amend" and stays unknown_prompt. The pyte screen reads
    # "Tab to amend", and the bridge uses it first when a screen exists.
    return plain_screen_text(raw)


def _classify_local(provider: str, raw_prompt: str) -> str:
    """Determine the local_name for a given provider and prompt text."""
    if provider == "claude_code":
        text = _plain_text(raw_prompt)
        # Trust prompt takes priority (it also matches WAITING pattern sometimes). The
        # dialog's shape is checked, not its words: a file preview with the words sits above
        # a permission dialog, which must not be offered the trust approve. The raw tail can
        # miss the title, so the option rows and footer alone also name a trust card. Its
        # approve still needs the cursor on the trust row of a whole dialog (title included)
        # on the live screen, so such a card is deny-only when the title is not there.
        if claude_trust_dialog_on_screen(text) or claude_trust_dialog_shape_in_capture(text):
            return "trust_prompt"
        # The bypass-mode warning and the model-upgrade nudge are answered by CAO itself at
        # startup, and Enter on them is the wrong answer: the cursor is on "No, exit" (Claude
        # Code quits) or on "Yes" (the model settings change and Claude Code restarts). Their
        # footer ("enter to confirm · esc to cancel") also matches the waiting pattern, so
        # they are named before it and are never offered an approve.
        if re.search(CLAUDE_BYPASS_PATTERN, text):
            return "bypass_prompt"
        if re.search(CLAUDE_MODEL_UPGRADE_PATTERN, text):
            return "model_upgrade_prompt"
        # The plan dialog has its own reason because Enter on it does not mean "approve":
        # it selects the row under the cursor, and the first row turns on auto mode. It is
        # checked BEFORE the waiting pattern: a version that draws "Enter to confirm ·" or
        # "↑/↓ to navigate" under it would otherwise be a permission request, whose approve is
        # a bare Enter. The plan dialog needs a row that is exactly "Would you like to
        # proceed?", and the Bash dialog asks "Do you want to proceed?".
        if find_claude_plan_dialog(text) is not None:
            return "plan_approval"
        if re.search(CLAUDE_WAITING_PATTERN, text):
            return "permission_request"
        # A footer a narrow pane wrapped or cut matches no single-row pattern, but the status
        # reads it as waiting through the screen rule. Same detector, so the same answer. After
        # the plan dialog, whose own footer ("... · esc to cancel") the rule also reads.
        if claude_footer_waiting_on_screen([r for r in text.split("\n") if r.strip()][-25:]):
            return "permission_request"
        # The trust words with no whole trust dialog: a capture that lost the title (the raw
        # fallback passes only the last 1024 characters) or that is cut. It is a trust card, so
        # its approve is offered and sent only when the live screen shows the cursor on the
        # trust row of a whole trust dialog. Otherwise the card is deny-only. It comes after
        # the permission and plan checks, so the words in a preview above them do not count.
        if re.search(CLAUDE_TRUST_PATTERN, text):
            return "trust_prompt"
        return "unknown_prompt"

    elif provider == "kiro_cli":
        # TUI permission pattern (check specific patterns before the generic "trust" word)
        if re.search(KIRO_TUI_PATTERN, raw_prompt):
            return "permission_request"
        # Legacy permission pattern
        if kiro_has_legacy_permission_prompt(raw_prompt):
            return "permission_request"
        # Trust-related wording (generic, checked last)
        if re.search(r"trust", raw_prompt, re.IGNORECASE):
            return "trust_prompt"
        return "unknown_prompt"

    elif provider == "codex":
        # Trust prompt
        if any(
            re.search(pattern, raw_prompt)
            for pattern in (CODEX_TRUST_PATTERN, CODEX_TRUST_PATTERN_V2, CODEX_TRUST_PATTERN_V3)
        ):
            return "trust_prompt"
        # Approval request
        if re.search(CODEX_WAITING_PATTERN, raw_prompt, re.MULTILINE):
            return "approval_request"
        return "unknown_prompt"

    else:
        return "unknown_prompt"


# ---------------------------------------------------------------------------
# ApprovalDecision enum
# ---------------------------------------------------------------------------


class ApprovalDecision(str, Enum):
    """Possible decisions a user can make on an approval interrupt."""

    APPROVE = "approve"
    DENY = "deny"
    EDIT = "edit"


class DeliveryError(RuntimeError):
    """Raised when delivering a resolved decision to the terminal fails.

    The interrupt is left UNRESOLVED (retryable): the caller should surface a
    non-success result so a later resume can re-attempt delivery rather than
    stranding the terminal on a silent failure.
    """


# Per-terminal delivery lock with reference counting. Incremented before any
# await (loop-atomic with get/create) so queued waiters keep the entry alive;
# popped only at zero refs (no holder AND no waiters); decrement→pop has no
# await between them so nothing can interleave.
class _RefCountedLock:
    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock: asyncio.Lock = asyncio.Lock()
        self.refs: int = 0


# Deliveries run to completion (no hard timeout): asyncio.wait_for would cancel
# only the awaiter, leaving the to_thread worker alive to paste LATE — after a
# retry has already delivered a different decision (a record/side-effect skew).
# We instead measure duration and warn if a delivery is pathologically slow,
# keeping the diagnostic signal without orphaning the worker.
_DELIVERY_SLOW_WARN_SECONDS = 15.0


# ---------------------------------------------------------------------------
# Interrupt dataclass
# ---------------------------------------------------------------------------


@dataclass
class Interrupt:
    """Record of a pending or resolved approval request."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    reason: str = ""
    message: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    options: List[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    expires_at: Optional[str] = None
    resolved: bool = False
    outcome: Optional[str] = None
    # Approve is an Enter that is sent only after the screen shows the cursor on a numbered row
    # whose text is exactly "Yes" (see ``_deliver_yes_enter``). Never on the wire.
    approve_needs_yes: bool = False


# ---------------------------------------------------------------------------
# AnswerDelivery protocol (for dependency injection in tests)
# ---------------------------------------------------------------------------


class AnswerDelivery(Protocol):
    """Protocol for delivering an answer to a terminal."""

    def send_input(
        self, terminal_id: str, text: str, **kwargs: Any
    ) -> None: ...  # pragma: no cover

    def send_special_key(self, terminal_id: str, key: str) -> bool: ...  # pragma: no cover


class TerminalServiceAnswerDelivery:
    """Production ``AnswerDelivery`` backed by ``terminal_service``.

    Delivers a resolved approval decision to the waiting CLI by driving the same
    tmux input path the rest of CAO uses. ``terminal_service`` is imported lazily
    (mirroring ``approval_bridge``) so the metadata-only ``services/agui`` package
    keeps its import graph free of the heavy terminal layer at module load.

    Methods are blocking and are invoked from a **worker thread** (via
    ``asyncio.to_thread`` inside the shielded ``_deliver_and_commit`` task).
    They must stay thread-safe and must not assume an event loop is running in
    the current thread. The per-terminal lock that serializes deliveries is held
    by the async construct above — these methods just perform the I/O.
    """

    def send_input(self, terminal_id: str, text: str, **kwargs: Any) -> None:
        from cli_agent_orchestrator.services import terminal_service

        # Clear any partially-entered input before pasting so a retry REPLACES
        # rather than APPENDS. Idempotent on an empty prompt line; corrective if
        # a prior attempt pasted text but failed before Enter. Best-effort: a
        # failed clear must not fail the delivery itself.
        try:
            terminal_service.send_special_key(terminal_id, "C-u")
        except Exception:
            logger.debug("line-clear before paste failed for terminal %s", terminal_id)
        terminal_service.send_input(terminal_id, text)

    def send_special_key(self, terminal_id: str, key: str) -> bool:
        from cli_agent_orchestrator.services import terminal_service

        return terminal_service.send_special_key(terminal_id, key)


# ---------------------------------------------------------------------------
# Per-provider answer translation
# ---------------------------------------------------------------------------

# ANSI/VT escape sequences: CSI (ESC[ ... final), OSC (ESC] ... BEL/ST), and
# lone two-char escapes (ESC + Fe). C0/C1 control bytes (incl. NUL) are stripped
# separately, preserving only tab/newline/carriage-return.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL or ST
    r"|\x1b[@-Z\\-_]"  # two-char escapes
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _sanitize_edited_text(text: str) -> str:
    """Strip ANSI/VT escape sequences and control bytes (incl. NUL) from
    operator-supplied edit text before it is written to a terminal via
    ``send_input``, and collapse it to a SINGLE line.

    An edited answer is a single line. Now that delivery is wired to a live PTY,
    a bare CR/LF in the edit text would submit (Enter) mid-answer and could
    inject a follow-on command line (e.g. ``"y\\rrm -rf ~"``). So carriage
    returns are removed and the text is truncated at the first newline, in
    addition to stripping ANSI/VT sequences and C0/C1 control bytes. Horizontal
    tab is preserved. Any bare ESC left after escape-sequence removal is caught
    by the control-byte pass (0x1b is within \\x0e-\\x1f). (P1-4 + WS-2.)
    """
    without_ansi = _ANSI_ESCAPE_RE.sub("", text)
    stripped = _CONTROL_CHARS_RE.sub("", without_ansi)
    # Single-line only: drop CR, then keep everything before the first LF so an
    # edited answer can neither submit itself nor smuggle a second line.
    return stripped.replace("\r", "").split("\n", 1)[0]


_CLAUDE_PLAN_REASON = "claude-code:plan_approval"


_CLAUDE_TRUST_REASON = "claude-code:trust_prompt"
_CLAUDE_PERMISSION_REASON = "claude-code:permission_request"


class _EnterRefused(ValueError):
    """An Enter was not sent because CAO did not see the cursor on the row it means to select.

    ``resume`` raises it as a ``ValueError``, which is how every other refusal reaches the
    caller (422 on REST, ``RUN_ERROR`` on the run plane). The interrupt stays pending."""


# Before an Enter, CAO reads the screen and needs the cursor on the row it means to select in
# TWO reads in a row, one interval apart. Any read in between that shows another row or no
# dialog starts the count again. One read is not enough: a frame CAO reads can be older than a
# key a person pressed or than CAO's own last key (the screen is fed through the pipe-pane
# reader, so it can lag the pane), and a lagging frame can show the target row while the pane
# is already one row past it. After a key of its own, CAO also waits one interval before the
# first confirming read, so that key has had time to be drawn.
#
# The wait is bounded. At most ``_PLAN_CURSOR_POLLS`` reads, and the first read of a plan
# answer waits one interval, so the whole wait is at most 6 * 0.2 = 1.2 seconds (the count
# running out sends no Enter and refuses the answer). A plan answer that succeeds on the
# first two reads costs two intervals, 0.4 seconds. The trust prompt sends no key before its
# Enter, so its first read is at once and its whole wait is at most 2 * 0.2 = 0.2 seconds.
_PLAN_CURSOR_POLLS = 6
_TRUST_CURSOR_POLLS = 2
_CURSOR_CONFIRMATIONS = 2
_CURSOR_POLL_SECONDS = 0.2


def _claude_approve_needs_yes_row(provider: str, reason: str, shown: str) -> bool:
    """Whether a Claude Code card's approve has to be an Enter on a row seen to say ``Yes``.

    Approve is a bare Enter unless this is true, and Enter selects the row under the cursor, so
    it is only safe on a row CAO has identified. The plan dialog (a walk to one row) and the
    workspace trust prompt (the trust row) have their own checks. A ``permission_request``
    needs the cursor on a row that is exactly ``Yes`` unless its footer is a legacy footer. A
    dialog with a legacy footer (see ``footer_matches_legacy_pattern``) keeps the bare Enter it
    had before #1783, including on the raw path, where a legacy footer followed by blank
    rows used to be missed and is now read as waiting. That is the known limit of this check,
    not a verified row.

    ``unknown_prompt`` is left as it was before #1783. No screen #1783 newly reads as
    waiting reaches that reason: every one of them is a plan dialog, a footer the waiting
    pattern matches, or a wrapped or cut footer, and ``classify_reason`` names each of those
    before it falls through to ``unknown_prompt``; the sweep test
    ``test_no_screen_the_status_rule_reads_as_waiting_is_an_unknown_prompt`` pins it.
    """
    if provider != "claude_code" or reason != _CLAUDE_PERMISSION_REASON:
        return False
    text = plain_screen_text(shown)
    # The trust words on screen: this can be a trust dialog that the shape check missed, with
    # the cursor on "No, exit". A bare Enter there quits Claude Code, so the legacy footer
    # gets no bare Enter. A real permission dialog (a preview with the words above it) still
    # gets its approve on the row that is exactly "Yes".
    if re.search(CLAUDE_TRUST_PATTERN, text):
        return True
    return not claude_footer_matches_legacy_pattern(text)


def _cursor_on_yes(screen: Optional[str]) -> bool:
    """Whether the cursor is seen on a numbered row that is exactly ``Yes`` on this screen."""
    return claude_cursor_option_text(plain_screen_text(screen or "")) == "Yes"


def _plan_cursor_on_keep_mode(screen: Optional[str]) -> bool:
    """Whether the cursor is on the "Yes, manually approve edits" row of a live plan dialog."""
    dialog = find_claude_plan_dialog(plain_screen_text(screen or ""))
    return (
        dialog is not None
        and dialog.live
        and dialog.cursor is not None
        and CLAUDE_PLAN_KEEP_MODE_OPTION.fullmatch(dialog.options[dialog.cursor]) is not None
    )


def _trust_cursor_on_trust_row(screen: Optional[str]) -> bool:
    """Whether the cursor is seen on the trust row ("Yes, I trust this folder|repository")."""
    return claude_trust_cursor_on_trust_row(plain_screen_text(screen or ""))


def _claude_plan_approve_keys(dialog_text: Optional[str]) -> List[str]:
    """Keys that approve a Claude Code plan without changing the permission mode.

    Enter selects the row under the cursor, so a bare Enter approves whatever row the cursor
    is on (on 2.1.351 the first, "Yes, and use auto mode"). The row to approve is the one whose
    text is "Yes, manually approve edits". It is found in the rows of ``dialog_text`` by that
    text, and reached from the row the cursor is on now: Down or Up once per row, then Enter.
    The caller sends the walk and checks the cursor again before that Enter (see
    ``AgentHandoffWithApproval._deliver_plan_walk``).

    Raises ``ValueError`` and sends nothing when ``dialog_text`` is not a live plan dialog,
    when its rows are not numbered 1..n, when the cursor is not on exactly one row, or when
    not exactly one row has that text (another version, another wording).
    """
    dialog = find_claude_plan_dialog(plain_screen_text(dialog_text or ""))
    if dialog is None or not dialog.live:
        raise ValueError(
            "Cannot approve this plan: the plan dialog is no longer on screen as it was shown."
        )
    if dialog.cursor is None:
        raise ValueError("Cannot approve this plan: the selection cursor is not on one option.")
    targets = [
        i for i, text in enumerate(dialog.options) if CLAUDE_PLAN_KEEP_MODE_OPTION.fullmatch(text)
    ]
    if len(targets) != 1:
        raise ValueError(
            "Cannot approve this plan: the dialog has no 'Yes, manually approve edits' option, "
            "so approving could change the permission mode. Answer it in the terminal."
        )
    if targets[0] == len(dialog.options) - 1:
        # A cursor on the last row is not read as a live dialog, so after the walk CAO could
        # not confirm the cursor on that row before Enter. Refuse before any key is sent.
        raise ValueError(
            "Cannot approve this plan: 'Yes, manually approve edits' is the last option, "
            "where the cursor cannot be confirmed before Enter. Answer it in the terminal."
        )
    steps = targets[0] - dialog.cursor
    return ["Down" if steps > 0 else "Up"] * abs(steps) + ["Enter"]


def _translate_decision(
    provider: str,
    decision: ApprovalDecision,
    edited_text: Optional[str] = None,
    *,
    reason: str = "",
    needs_yes: bool = False,
) -> Dict[str, Any]:
    """Translate a user decision into provider-specific terminal input.

    Returns a dict with one of:
    - {"type": "text", "value": str} for text input
    - {"type": "key", "value": str} for one special key
    - {"type": "keys", "value": list[str]} for an ordered key sequence
    - {"type": "plan_walk"} for approving a Claude Code plan, and {"type": "trust_enter"} for
      approving the workspace trust prompt, and {"type": "yes_enter"} for approving any other
      Claude Code permission dialog that has no legacy footer: the screen is read at the
      moment of delivery, under the per-terminal lock, and Enter is sent only if the cursor is
      on the row to select (see ``_deliver_plan_walk``, ``_deliver_trust_enter`` and
      ``_deliver_yes_enter``)
    Existing providers retain their single-action behavior.

    ``reason`` matters only for the Claude Code plan dialog, where approve is a walk to one
    option, and the workspace trust prompt, where approve is an Enter checked against the
    screen. ``needs_yes`` is the same for a Claude Code ``permission_request`` that has no legacy
    footer: an Enter checked against a row that is exactly ``Yes``. None of them is a bare
    Enter.
    """
    if decision == ApprovalDecision.EDIT:
        # Edit always sends the edited text, sanitized against terminal escape
        # injection (ANSI/VT sequences + control bytes) before send_input.
        sanitized = _sanitize_edited_text(edited_text or "")
        if not sanitized.strip():
            raise ValueError(
                "Edit text is empty after sanitization (control characters / "
                "leading newlines stripped). Provide visible text content."
            )
        return {"type": "text", "value": sanitized}

    if provider == "claude_code":
        if decision == ApprovalDecision.APPROVE:
            if reason == _CLAUDE_PLAN_REASON:
                return {"type": "plan_walk"}
            if reason == _CLAUDE_TRUST_REASON:
                return {"type": "trust_enter"}
            if needs_yes:
                return {"type": "yes_enter"}
            return {"type": "key", "value": "Enter"}
        else:  # deny
            return {"type": "key", "value": "Escape"}

    elif provider == "omp":
        # OMP 17.2.10's selector starts with Approve selected. Enter submits
        # approve; Down then Enter selects and submits Deny.
        if decision == ApprovalDecision.APPROVE:
            return {"type": "key", "value": "Enter"}
        else:  # deny
            return {"type": "keys", "value": ["Down", "Enter"]}

    elif provider == "kiro_cli":
        if decision == ApprovalDecision.APPROVE:
            return {"type": "text", "value": "y"}
        else:  # deny
            return {"type": "text", "value": "n"}

    elif provider == "codex":
        if decision == ApprovalDecision.APPROVE:
            return {"type": "text", "value": "y"}
        else:  # deny
            return {"type": "text", "value": "n"}

    else:
        # Generic fallback
        if decision == ApprovalDecision.APPROVE:
            return {"type": "text", "value": "y"}
        else:
            return {"type": "text", "value": "n"}


# Default options per reason category
_DEFAULT_OPTIONS: Dict[str, List[str]] = {
    "permission_request": ["approve", "deny", "edit"],
    "trust_prompt": ["approve", "deny"],
    "approval_request": ["approve", "deny", "edit"],
    "unknown_prompt": ["approve", "deny"],
}

# Full-reason overrides, checked before the category defaults.
#
# Claude Code's tool-permission dialog is a selector (Yes / Yes, and ... / No)
# with no free-text field, and amending the request needs a Tab first. An
# ``edit`` answer is delivered as typed text followed by Enter, which this
# dialog does not take as an amendment, so the operator's text never reaches
# the agent. ``edit`` is therefore not offered here, and ``resume`` rejects it
# (``decision not in interrupt.options``) before anything is typed.
#
# The plan dialog is a selector too. Its approve is offered only while the dialog on screen
# has an option that approves without changing the permission mode (see
# ``AgentHandoffWithApproval.on_provider_waiting``); deny is Escape and always works.
_REASON_OPTIONS: Dict[str, List[str]] = {
    "claude-code:permission_request": ["approve", "deny"],
    _CLAUDE_PLAN_REASON: ["approve", "deny"],
    # Startup dialogs CAO answers itself. Approve would be an Enter on the row the cursor is
    # on, and that row is "No, exit" (bypass) or the upgrade's "Yes". Deny is Escape. On the
    # bypass warning Escape is the dialog's own "esc to cancel", so it is offered. On the model
    # upgrade a live run showed Escape leaving the prompt standing (the startup handler types
    # "2" instead), so a deny would do nothing while the card looked answered: no action.
    "claude-code:bypass_prompt": ["deny"],
    "claude-code:model_upgrade_prompt": [],
}


def _options_for_reason(reason: str) -> List[str]:
    """Determine available options based on the classified reason."""
    override = _REASON_OPTIONS.get(reason)
    if override is not None:
        return list(override)
    # Extract local_name from "namespace:local_name"
    parts = reason.split(":", 1)
    local_name = parts[1] if len(parts) == 2 else reason
    return list(_DEFAULT_OPTIONS.get(local_name, ["approve", "deny"]))


# ---------------------------------------------------------------------------
# Registry bounds
# ---------------------------------------------------------------------------

_REGISTRY_CAP = 1000
_RESOLVED_TTL_SECONDS = 300.0


# ---------------------------------------------------------------------------
# AgentHandoffWithApproval construct
# ---------------------------------------------------------------------------


class AgentHandoffWithApproval(AguiConstruct):
    """L2 construct managing the full human-in-the-loop approval lifecycle.

    Features:
    - Creates Interrupt records when a provider enters WAITING_USER_ANSWER.
    - Resolves interrupts exactly once (lock-guarded).
    - Translates decisions to per-provider terminal input.
    - Expires interrupts with zero keystrokes on status transitions.
    - Bounded registry with TTL eviction for resolved entries.

    Concurrency invariant (single event loop):
        ``resume()`` holds an ``asyncio.Lock`` only for the check-then-register
        step (idempotency check, decision validation, and creating the single
        authoritative per-interrupt delivery task). Actual delivery + state
        commit run in ``_deliver_and_commit`` as a SHIELDED task OUTSIDE the
        lock, so (a) a stuck backend delivery cannot block approvals for other
        interrupts (P2), and (b) a cancelled awaiter cannot abort the
        delivery+commit and let a retry deliver a contrary decision (P1) —
        concurrent resumes of the same interrupt join the one in-flight task.
        The sync methods ``on_provider_waiting()`` and ``expire()`` mutate the
        same shared registries WITHOUT the lock; this is safe ONLY when every
        caller runs on the one asyncio event loop (the CAO server model),
        because control yields only at ``await`` points. Do NOT call these
        methods from a separate OS thread or a second event loop.
    """

    def __init__(
        self,
        emitter: UiEmitter,
        answer_delivery: Optional[AnswerDelivery] = None,
        get_screen_fn: Optional[Callable[[str], Optional[str]]] = None,
    ) -> None:
        """Create the construct.

        ``get_screen_fn(terminal_id)`` returns the rendered screen text now. It is needed by
        three Claude Code approves, each of which reads the row the cursor is on at the
        moment of the answer: the plan approve (a walk to "Yes, manually approve edits"), the
        trust approve (an Enter on the trust row) and the exact-"Yes" approve
        (an Enter on a numbered row that is exactly "Yes"). Without it none of the three is
        offered and each is refused, so those dialogs become deny only.
        """
        super().__init__(emitter)
        self._answer_delivery = answer_delivery
        self._get_screen_fn = get_screen_fn
        self._interrupts: Dict[str, Interrupt] = {}
        # Map terminal_id -> interrupt_id for quick lookup of open interrupts
        self._terminal_to_interrupt: Dict[str, str] = {}
        self._lock = asyncio.Lock()
        # Track resolution timestamps for TTL eviction
        self._resolved_at: Dict[str, float] = {}
        # Authoritative per-interrupt delivery+commit task. A concurrent resume
        # JOINS the in-flight task instead of starting a second delivery, and
        # the task is SHIELDED from awaiter cancellation, so an aborted
        # /agui/v1/run stream cannot let a retry deliver a contrary decision (P1).
        self._inflight: Dict[str, asyncio.Task] = {}
        # Number of keys in a multi-key action that have been delivered. A
        # retry after a partial delivery resumes at the first unsent key rather
        # than replaying a selector movement against the live terminal state.
        self._delivery_progress: Dict[str, int] = {}
        # Original decision for a partially delivered multi-key action. A
        # contrary retry must continue the original terminal selection rather
        # than applying a new decision to the already-moved selector.
        self._delivery_decisions: Dict[str, ApprovalDecision] = {}
        # Per-terminal delivery locks. A delivery worker OUTLIVES its interrupt's
        # registry state (a status flap can expire interrupt A and open a new
        # interrupt B on the SAME terminal while A's worker is still pasting), and
        # _inflight is keyed by interrupt id — so per-interrupt join alone does
        # NOT serialize two workers that target the same terminal. This lock
        # (acquired INSIDE the shielded delivery task, so awaiter cancellation
        # cannot skip it) serializes physical delivery per terminal without the
        # construct-wide blast radius. Bounded by the count of distinct terminals
        # that ever received an approval delivery.
        self._delivery_locks: Dict[str, _RefCountedLock] = {}

    def handle_frame(
        self, agui_type: str, data: Dict[str, Any], event_id: Optional[str] = None
    ) -> None:
        """Not used for event-driven processing; this construct is API-driven."""
        pass

    def projection(self) -> Dict[str, Any]:
        """Return current state as JSON-serializable dict."""
        return {
            "pending": [_interrupt_to_dict(i) for i in self._interrupts.values() if not i.resolved],
            "total": len(self._interrupts),
        }

    def on_provider_waiting(
        self,
        terminal_id: str,
        provider: str,
        raw_prompt: str,
        session_name: Optional[str] = None,
    ) -> Interrupt:
        """Create an Interrupt when a provider enters WAITING_USER_ANSWER.

        Classifies the reason, builds the interrupt record, emits an
        approval_card UI intent, and returns the interrupt.
        """
        reason = classify_reason(provider, raw_prompt)
        # Metadata-only contract (docs/agui.md, "privacy tests"): the raw prompt
        # is terminal-stdout BODY and must never reach the AG-UI wire. The
        # classified category is carried by `reason`; the human-readable body is
        # dropped here so it is absent from the approval_card props, the
        # Interrupt record, and any run-plane snapshot. (WS-2 privacy.)
        message = ""

        options = _options_for_reason(reason)
        needs_yes = _claude_approve_needs_yes_row(provider, reason, raw_prompt)
        # Every approve below needs a screen to check the cursor on, now and again when the
        # operator answers. With no screen (``CAO_PYTE_STATUS=false``, a terminal the status
        # monitor has not drawn yet, a reader that fails) it could never be sent, so it is not
        # offered; the answer would only be refused.
        has_screen = (
            reason in (_CLAUDE_PLAN_REASON, _CLAUDE_TRUST_REASON) or needs_yes
        ) and self._live_screen(terminal_id) is not None
        if reason == _CLAUDE_PLAN_REASON and not (
            has_screen and self._can_approve_plan(raw_prompt)
        ):
            # No option on this dialog approves it without changing the permission mode (or
            # nothing can read the cursor), so approve is not offered. Same as ``edit`` on
            # a permission dialog: the answer is refused (422 / RUN_ERROR) before a key is sent.
            options = [o for o in options if o != ApprovalDecision.APPROVE.value]
        if reason == _CLAUDE_TRUST_REASON and not (
            has_screen and claude_trust_cursor_on_trust_row(plain_screen_text(raw_prompt))
        ):
            # Approve is a bare Enter, which selects the row under the cursor. Since 2.1.250 the
            # cursor starts on "No, exit", which quits Claude Code. So approve is offered only
            # when the cursor is seen on the trust row. A screen with no cursor row
            # (the raw fallback, a selection drawn in inverse video) does not show that. The
            # answer reads the screen again before its Enter, so a screen reader is needed.
            options = [o for o in options if o != ApprovalDecision.APPROVE.value]
        if needs_yes and not (has_screen and _cursor_on_yes(raw_prompt)):
            # Same for any other dialog the status rule newly reads as waiting: Enter selects
            # the row under the cursor, so approve is offered only when the cursor is on a row
            # that is exactly "Yes" (not "Yes, and don't ask again" or "Yes, and use auto mode").
            options = [o for o in options if o != ApprovalDecision.APPROVE.value]

        interrupt = Interrupt(
            reason=reason,
            message=message,
            metadata={
                "provider": provider,
                "terminal_id": terminal_id,
                "session_name": session_name,
                "source_event_id": None,
            },
            options=options,
            approve_needs_yes=needs_yes,
        )

        self._interrupts[interrupt.id] = interrupt
        self._terminal_to_interrupt[terminal_id] = interrupt.id

        # Evict if over cap
        self._evict_if_needed()

        # Emit approval_card UI intent
        try:
            self.emit(
                "approval_card",
                {
                    "interrupt_id": interrupt.id,
                    "reason": reason,
                    "message": message,
                    "options": options,
                    "provider": provider,
                    "terminal_id": terminal_id,
                },
                terminal_id=terminal_id,
                session_name=session_name,
            )
        except (ValueError, RuntimeError):
            # Emit failure should not block interrupt creation
            logger.debug("Failed to emit approval_card for interrupt %s", interrupt.id)

        return interrupt

    def _live_screen(self, terminal_id: Optional[str]) -> Optional[str]:
        """The screen text now, or None when there is no reader, no terminal or no screen."""
        if self._get_screen_fn is None or not terminal_id:
            return None
        try:
            return self._get_screen_fn(terminal_id)
        except Exception:
            logger.debug("Failed to read the screen of terminal %s", terminal_id)
            return None

    def _can_approve_plan(self, shown: str) -> bool:
        """Whether approving the plan on this card can pick the option that keeps the mode."""
        try:
            _claude_plan_approve_keys(shown)
        except ValueError:
            return False
        return True

    async def resume(
        self,
        interrupt_id: str,
        decision: ApprovalDecision,
        edited_text: Optional[str] = None,
    ) -> Interrupt:
        """Resolve an interrupt with the user's decision.

        Lock-guarded for exactly-once resolution. Returns the interrupt
        (with outcome set). If already resolved, returns the recorded outcome
        with no side effects (idempotent).

        Delivery ordering (P1): the decision is delivered to the terminal
        BEFORE the interrupt is committed as resolved. Delivery runs off the
        event loop via ``asyncio.to_thread`` (P2) so blocking backend I/O never
        stalls the loop. On delivery failure the interrupt is left UNRESOLVED
        and ``DeliveryError`` is raised, so the caller reports a non-success
        result and a later resume can re-attempt (retryable policy).

        Raises:
            KeyError: if interrupt_id is unknown
            ValueError: if decision is invalid for this interrupt
            DeliveryError: if delivering the decision to the terminal failed
        """
        async with self._lock:
            interrupt = self._interrupts.get(interrupt_id)
            if interrupt is None:
                raise KeyError(f"Unknown interrupt: {interrupt_id}")

            # Idempotent: already resolved -> return recorded outcome.
            if interrupt.resolved:
                return interrupt

            # If an authoritative delivery+commit is already in flight for THIS
            # interrupt, JOIN it rather than starting a second one (P1): a retry
            # (possibly with a contrary decision) must never overtake a delivery
            # already under way. The first decision to reach here wins.
            task = self._inflight.get(interrupt_id)
            if task is None:
                # Once a multi-key action has physically delivered a prefix,
                # retries must remain pinned to that original decision. The
                # presence of a pinned decision proves that at least one key
                # was delivered; with zero delivered keys, callers may retry
                # with a different valid decision.
                pinned_decision = self._delivery_decisions.get(interrupt_id)
                if pinned_decision is not None:
                    decision = pinned_decision

                # Validate the effective decision under the lock so an invalid
                # decision is rejected without starting any delivery.
                if decision.value not in interrupt.options:
                    raise ValueError(
                        f"Decision '{decision.value}' not supported for this interrupt. "
                        f"Allowed: {interrupt.options}"
                    )
                if decision == ApprovalDecision.EDIT:
                    if not edited_text or not edited_text.strip():
                        raise ValueError("Edit decision requires non-empty edited_text")
                    if len(edited_text) > 4000:
                        raise ValueError(
                            f"edited_text too long ({len(edited_text)} chars, max 4000)"
                        )

                terminal_id = interrupt.metadata.get("terminal_id")
                provider = interrupt.metadata.get("provider", "")
                # A retry after part of a key sequence was delivered is pinned to the
                # original decision above, so this rebuilds the same fixed sequence and
                # the delivery resumes at the first unsent key (_delivery_progress).
                action = _translate_decision(
                    provider,
                    decision,
                    edited_text,
                    reason=interrupt.reason,
                    needs_yes=interrupt.approve_needs_yes,
                )

                task = asyncio.ensure_future(
                    self._deliver_and_commit(interrupt, decision, terminal_id, provider, action)
                )
                self._inflight[interrupt_id] = task

                def _cleanup(_t: "asyncio.Future[Interrupt]", _iid: str = interrupt_id) -> None:
                    # Remove from the in-flight registry only AFTER delivery +
                    # state reconciliation finish (success OR DeliveryError), so a
                    # retry after a genuine failure can re-attempt.
                    self._inflight.pop(_iid, None)
                    # Retrieve any exception so that, if every awaiter was
                    # cancelled and no retry ever joins, asyncio does not log a
                    # spurious "Task exception was never retrieved".
                    if not _t.cancelled():
                        _t.exception()

                task.add_done_callback(_cleanup)

        # Await the authoritative task OUTSIDE the construct lock, SHIELDED from
        # our own cancellation. Holding the lock only for check+register (never
        # across the unbounded backend delivery) bounds a stuck delivery's blast
        # radius to its own interrupt (P2). Shielding means a cancelled awaiter
        # (e.g. an aborted /agui/v1/run stream) cannot abort the delivery+commit
        # and let a retry deliver a contrary decision (P1); the task runs to
        # completion regardless of the awaiter's fate.
        return await asyncio.shield(task)

    async def _deliver_and_commit(
        self,
        interrupt: Interrupt,
        decision: ApprovalDecision,
        terminal_id: Optional[str],
        provider: str,
        action: Dict[str, Any],
    ) -> Interrupt:
        """Authoritative delivery + state commit for a single interrupt.

        Runs as a shielded task (see ``resume``). Delivers the decision to the
        terminal off the event loop via ``asyncio.to_thread`` (blocking tmux /
        Herdr I/O must never stall the loop), then commits resolution. On
        delivery failure the interrupt is left UNRESOLVED and ``DeliveryError``
        is raised (retryable) — unless a concurrent ``expire()`` already
        resolved it mid-flight, in which case expiry wins (nothing was
        delivered) and the failure is not advertised as retryable.
        """
        interrupt_id = interrupt.id
        if self._answer_delivery and terminal_id:
            # Serialize physical delivery PER TERMINAL: two workers must never
            # interleave keystrokes on the same terminal, even across different
            # interrupts (a status flap can expire this interrupt and open a new
            # one on the same terminal while this worker is still pasting). The
            # lock lives inside this shielded task, so awaiter cancellation cannot
            # skip it; per-terminal (not construct-wide) keeps P2 blast radius
            # bounded.
            #
            # Ref-counted: refs increments before any await (loop-atomic with
            # get/create) so a queued waiter always keeps the entry alive; pop
            # happens only at zero (no holder AND no waiters); decrement→pop has
            # no await between them so nothing can interleave; finally covers
            # success, DeliveryError, and both expiry returns.
            _entry = self._delivery_locks.get(terminal_id)
            if _entry is None:
                _entry = self._delivery_locks[terminal_id] = _RefCountedLock()
            _entry.refs += 1
            try:
                async with _entry.lock:
                    # Expiry-before-send: this interrupt may have expired while its
                    # delivery was QUEUED behind a stuck sibling delivery on the same
                    # terminal. Nothing has been sent for it yet, so expiry wins with
                    # ZERO keystrokes (delivery-beats-expire below applies only once
                    # keystrokes are actually in flight).
                    if interrupt.resolved:
                        return interrupt
                    _delivery_start = time.monotonic()
                    # In-flight watchdog: emit a WARNING while the worker is still
                    # running if it exceeds the threshold. Never cancels the worker.
                    _loop = asyncio.get_running_loop()
                    _watchdog_handle = _loop.call_later(
                        _DELIVERY_SLOW_WARN_SECONDS,
                        lambda: logger.warning(
                            "Approval delivery in-flight for interrupt %s on terminal %s "
                            "has exceeded %.1fs (still running)",
                            interrupt_id,
                            terminal_id,
                            _DELIVERY_SLOW_WARN_SECONDS,
                        ),
                    )
                    try:
                        if action["type"] == "text":
                            await asyncio.to_thread(
                                self._answer_delivery.send_input,
                                terminal_id,
                                action["value"],
                            )
                        elif action["type"] == "key":
                            await asyncio.to_thread(
                                self._answer_delivery.send_special_key,
                                terminal_id,
                                action["value"],
                            )
                        elif action["type"] == "plan_walk":
                            await self._deliver_plan_walk(terminal_id)
                        elif action["type"] == "trust_enter":
                            await self._deliver_trust_enter(terminal_id)
                        elif action["type"] == "yes_enter":
                            await self._deliver_yes_enter(terminal_id)
                        elif action["type"] == "keys":
                            keys = action["value"]
                            start_index = self._delivery_progress.get(interrupt_id, 0)
                            for index in range(start_index, len(keys)):
                                await asyncio.to_thread(
                                    self._answer_delivery.send_special_key,
                                    terminal_id,
                                    keys[index],
                                )
                                # Advance only after the backend call returns:
                                # a failed key remains retryable, while a
                                # successfully delivered prefix is not replayed.
                                self._delivery_progress[interrupt_id] = index + 1
                                self._delivery_decisions.setdefault(interrupt_id, decision)
                    except _EnterRefused:
                        # Nothing wrong with the terminal: CAO did not see the cursor on the
                        # row it means to select, so it sent no Enter. The interrupt stays
                        # pending and the caller gets the refusal as a ValueError. Nothing is
                        # kept: Up or Down keys already sent are not a decision, and the next
                        # answer (an approve or a deny) starts from the screen as it is then.
                        self._delivery_progress.pop(interrupt_id, None)
                        self._delivery_decisions.pop(interrupt_id, None)
                        if interrupt.resolved:
                            return interrupt
                        raise
                    except Exception as e:
                        # Reconcile a concurrent expire() (unlocked sync path) that
                        # resolved this interrupt while the FAILED delivery was in
                        # flight: nothing was delivered, so expiry wins and the
                        # failure is NOT advertised as retryable.
                        if interrupt.resolved:
                            self._delivery_progress.pop(interrupt_id, None)
                            self._delivery_decisions.pop(interrupt_id, None)
                            logger.info(
                                "delivery failed but interrupt %s expired mid-flight;"
                                " honoring expiry",
                                interrupt_id,
                            )
                            return interrupt
                        # Retryable: leave the interrupt UNRESOLVED so a later resume
                        # can re-attempt; surface the failure to the caller.
                        logger.warning(
                            "Failed to deliver answer for interrupt %s: %s",
                            interrupt_id,
                            e,
                        )
                        raise DeliveryError(str(e)) from e
                    finally:
                        _watchdog_handle.cancel()
                    _elapsed = time.monotonic() - _delivery_start
                    if _elapsed > _DELIVERY_SLOW_WARN_SECONDS:
                        logger.warning(
                            "Slow answer delivery for interrupt %s: %.1fs"
                            " (backend may be degraded)",
                            interrupt_id,
                            _elapsed,
                        )
            finally:
                _entry.refs -= 1
                if _entry.refs == 0:
                    self._delivery_locks.pop(terminal_id, None)

        # Delivery-beats-expire: reaching here means delivery succeeded (or was
        # not applicable), so the terminal already received the input. Commit the
        # decision even if a concurrent expire() raced in during the await — the
        # record must reflect ground truth (delivered), not a mid-flight expiry.
        # (Committing overwrites any "expired" outcome expire() set; the
        # terminal-map guard tolerates its removal.)
        interrupt.resolved = True
        interrupt.outcome = decision.value
        self._resolved_at[interrupt_id] = time.monotonic()
        self._delivery_progress.pop(interrupt_id, None)
        self._delivery_decisions.pop(interrupt_id, None)
        if terminal_id and self._terminal_to_interrupt.get(terminal_id) == interrupt_id:
            del self._terminal_to_interrupt[terminal_id]

        # Emit resolution intent
        try:
            self.emit(
                "approval_card",
                {
                    "interrupt_id": interrupt_id,
                    "resolved": True,
                    "outcome": decision.value,
                    "provider": provider,
                    "terminal_id": terminal_id,
                },
                terminal_id=terminal_id,
                session_name=interrupt.metadata.get("session_name"),
            )
        except (ValueError, RuntimeError):
            logger.debug("Failed to emit resolution for interrupt %s", interrupt_id)

        return interrupt

    async def _send_key(self, terminal_id: str, key: str) -> None:
        assert self._answer_delivery is not None
        await asyncio.to_thread(self._answer_delivery.send_special_key, terminal_id, key)

    async def _cursor_reaches(
        self,
        terminal_id: str,
        on_row: Callable[[Optional[str]], bool],
        polls: int,
        *,
        wait_first: bool,
    ) -> bool:
        """Whether ``on_row`` holds for ``_CURSOR_CONFIRMATIONS`` reads of the screen in a row.

        At most ``polls`` reads, ``_CURSOR_POLL_SECONDS`` apart; with ``wait_first`` the first
        read waits one interval too. A read for which ``on_row`` is false starts the count
        again. False means CAO did not see the cursor on the row, and no Enter may be sent.
        See the comment on ``_PLAN_CURSOR_POLLS`` for why one read is not enough.
        """
        seen = 0
        for attempt in range(polls):
            if attempt or wait_first:
                await asyncio.sleep(_CURSOR_POLL_SECONDS)
            if on_row(await asyncio.to_thread(self._live_screen, terminal_id)):
                seen += 1
                if seen >= _CURSOR_CONFIRMATIONS:
                    return True
            else:
                seen = 0
        return False

    async def _deliver_plan_walk(self, terminal_id: str) -> None:
        """Approve a Claude Code plan: walk the cursor to "Yes, manually approve edits", Enter.

        Runs under the per-terminal delivery lock, so the screen it reads is not one a second
        walk on this terminal is about to change, and no other walk's keys come between this
        one's. The rule: Enter is sent only after CAO has just seen the cursor on that row. The
        keys are worked out from a screen read here, the Up or Down keys are sent, the screen is
        read again, and only then Enter. If the cursor is not on the row (a person pressed a key
        first, or the dialog changed), nothing more is sent, the interrupt stays pending and
        ``_EnterRefused`` carries the reason.

        Nothing is remembered between attempts. A retry after a refusal or a failed key works
        the walk out again from the screen as it is then, and checks before its own Enter.
        """
        try:
            keys = _claude_plan_approve_keys(
                await asyncio.to_thread(self._live_screen, terminal_id)
            )
        except ValueError as exc:
            raise _EnterRefused(str(exc)) from None
        for key in keys[:-1]:
            await self._send_key(terminal_id, key)
        # The screen was read to plan the walk, and any key of the walk was sent just now: the
        # confirming reads start one interval from here, so CAO's own key has been drawn.
        if not await self._cursor_reaches(
            terminal_id, _plan_cursor_on_keep_mode, _PLAN_CURSOR_POLLS, wait_first=True
        ):
            raise _EnterRefused(
                "Cannot approve this plan: the cursor is not on 'Yes, manually approve edits', "
                "so Enter was not sent. Answer it in the terminal."
            )
        await self._send_key(terminal_id, keys[-1])

    async def _deliver_trust_enter(self, terminal_id: str) -> None:
        """Approve the workspace trust prompt: Enter, only if the cursor is on the trust row now.

        The card offered approve because the cursor was on the trust row when the
        card was raised. The operator answers later, and a person may have moved the cursor
        since: Enter on "No, exit" quits Claude Code. So the screen is read again here, under
        the per-terminal lock, and no key is sent unless the cursor is seen on the trust row in
        two reads one interval apart. No key of CAO's own is pending, so the first read is at
        once.
        """
        if not await self._cursor_reaches(
            terminal_id, _trust_cursor_on_trust_row, _TRUST_CURSOR_POLLS, wait_first=False
        ):
            raise _EnterRefused(
                "Cannot approve this trust prompt: the cursor is not on 'Yes, I trust this "
                "folder' or 'Yes, I trust this repository', so Enter was not sent. Answer it "
                "in the terminal."
            )
        await self._send_key(terminal_id, "Enter")

    async def _deliver_yes_enter(self, terminal_id: str) -> None:
        """Approve a Claude Code dialog with one Enter, only if the cursor is on ``Yes`` now.

        For a dialog the card could only approve by a row it identified: the single-use ``Yes``
        of a Write, Edit or Bash permission dialog. Enter selects the row under the cursor, and
        the card was raised some time ago, so the screen is read again here, under the
        per-terminal lock, and no key is sent unless a numbered row that is exactly ``Yes``
        carries the cursor in two reads one interval apart (the same check as the trust
        prompt). On any miss nothing is sent and ``_EnterRefused`` carries the reason.
        """
        if not await self._cursor_reaches(
            terminal_id, _cursor_on_yes, _TRUST_CURSOR_POLLS, wait_first=False
        ):
            raise _EnterRefused(
                "Cannot approve this prompt: the cursor is not on a 'Yes' option, so Enter was "
                "not sent. Answer it in the terminal."
            )
        await self._send_key(terminal_id, "Enter")

    def expire(self, terminal_id: str) -> Optional[Interrupt]:
        """Expire the open interrupt for a terminal (zero keystrokes).

        Returns the expired interrupt, or None if no open interrupt exists.
        """
        interrupt_id = self._terminal_to_interrupt.get(terminal_id)
        if interrupt_id is None:
            return None

        interrupt = self._interrupts.get(interrupt_id)
        if interrupt is None or interrupt.resolved:
            # Clean up stale mapping
            self._terminal_to_interrupt.pop(terminal_id, None)
            return None

        # Resolve as expired with ZERO keystrokes
        interrupt.resolved = True
        interrupt.outcome = "expired"
        self._resolved_at[interrupt_id] = time.monotonic()
        self._delivery_progress.pop(interrupt_id, None)
        self._delivery_decisions.pop(interrupt_id, None)

        # Remove from terminal map
        del self._terminal_to_interrupt[terminal_id]

        # Emit expiration intent
        try:
            self.emit(
                "approval_card",
                {
                    "interrupt_id": interrupt_id,
                    "resolved": True,
                    "outcome": "expired",
                    "provider": interrupt.metadata.get("provider", ""),
                    "terminal_id": terminal_id,
                },
                terminal_id=terminal_id,
                session_name=interrupt.metadata.get("session_name"),
            )
        except (ValueError, RuntimeError):
            logger.debug("Failed to emit expiration for interrupt %s", interrupt_id)

        return interrupt

    def pending(self) -> List[Interrupt]:
        """Return all unresolved interrupts."""
        return [i for i in self._interrupts.values() if not i.resolved]

    def get_interrupt(self, interrupt_id: str) -> Optional[Interrupt]:
        """Return an interrupt by ID, or None if not found."""
        return self._interrupts.get(interrupt_id)

    def _evict_if_needed(self) -> None:
        """Evict resolved entries beyond the TTL, then oldest resolved if over cap."""
        now = time.monotonic()

        # First pass: evict resolved entries past TTL
        expired_ids = [
            iid
            for iid, resolved_time in self._resolved_at.items()
            if now - resolved_time >= _RESOLVED_TTL_SECONDS
        ]
        for iid in expired_ids:
            self._interrupts.pop(iid, None)
            self._resolved_at.pop(iid, None)

        # Second pass: if still over cap, evict oldest resolved first
        while len(self._interrupts) > _REGISTRY_CAP:
            # Find oldest resolved
            oldest_id = None
            oldest_time = float("inf")
            for iid, resolved_time in self._resolved_at.items():
                if resolved_time < oldest_time:
                    oldest_time = resolved_time
                    oldest_id = iid
            if oldest_id:
                self._interrupts.pop(oldest_id, None)
                self._resolved_at.pop(oldest_id, None)
            else:
                break  # No resolved entries to evict


def _interrupt_to_dict(interrupt: Interrupt) -> Dict[str, Any]:
    """Convert an Interrupt to a JSON-serializable dict."""
    return {
        "id": interrupt.id,
        "reason": interrupt.reason,
        "message": interrupt.message,
        "metadata": interrupt.metadata,
        "options": interrupt.options,
        "created_at": interrupt.created_at,
        "expires_at": interrupt.expires_at,
        "resolved": interrupt.resolved,
        "outcome": interrupt.outcome,
    }


__all__ = [
    "AgentHandoffWithApproval",
    "AnswerDelivery",
    "ApprovalDecision",
    "Interrupt",
    "classify_reason",
]
