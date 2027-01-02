"""Contract tests for the bundled ``cao-code-coach`` skill.

Its rules are pinned as whole, case-sensitive lines. The delivery-rule check runs against
in-memory mutations of the real text, so that it cannot pass vacuously, and the value words
of those rules are checked against the values that the server really uses.
"""

import inspect
from pathlib import Path

import pytest

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.models.terminal import TerminalInputBlockedReason
from cli_agent_orchestrator.utils import skills

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL = REPO_ROOT / "skills" / "cao-code-coach"
PACKAGE = REPO_ROOT / "src" / "cli_agent_orchestrator" / "skills" / "cao-code-coach"
SKILL_MD = CANONICAL / "SKILL.md"
# Each a whole line of the skill: a reworded rule, or one with an added exception, fails.
RULE_LINES = (
    '- **Standalone** (`load_skill(name="cao-code-coach")`, the primary path in CAO, or `/cao-code-coach [ref]`, which works only where the client installs the skill natively): coach the commit, diff, or files the user names. Skip Phase 3 if no Reviewer report exists. Send no callbacks.',
    "If the slice has more than about 120 changed code lines, ask the user, instead of Question 1, to split it into parts. In Standalone mode, coach the sub-slice that the user picks. In the CAO Gate, report `STOPPED_BEFORE_MASTERY (slice too large: <the user's split>)`, so that the supervisor assigns each part as its own gate.",
    "1. Strictly read-only: never edit, write, move, or delete repository files, and never run mutating shell commands (file writes, installs, `git commit`, `git checkout`, network calls).",
    "2. Call only two CAO MCP tools: `load_skill`, to load a skill, and `send_message`, only for the two logical CAO callbacks. Every other CAO MCP tool is forbidden, including `memory_*`, `store_lesson`, `report_outcome`, `update_metadata`, `delete_terminal`, `assign*`, `handoff`, `workflow_*`, and `emit_ui`.",
    "3. Ask strictly one question per turn, then stop. A partial answer, reflection, or clarification request does not permit a new question: reply to it and stop. Ask the next question only when the user asks to continue.",
    '4. Never accept a bare "I get it", a self-rating, or an agent-written answer as mastery evidence. Certify only the user\'s own reasoning at score `>= 3` on each Phase 2 area.',
    "The task supplies `SLICE_REF` (a diff file, or files with line ranges), the Reviewer report (or `REVIEWER_FINDINGS: NONE` for a reviewed part with no findings), the supervisor terminal ID, and on resume the prior `STOPPED_BEFORE_MASTERY` report for that `SLICE_REF`. The default `role: reviewer` grant has no shell (a profile's `allowedTools` can override it): read them with read-only file tools.",
    "`COACH_READY` and the final `GATE_STATUS` report are the two logical callbacks of one gate. Use the supervisor terminal ID only as `receiver_id`, or omit `receiver_id` to reach the assigning terminal.",
    "2. Before you show anything, call `send_message` with `COACH_READY | terminal=<CAO_TERMINAL_ID> | slice=<ref> | status=WAITING_FOR_USER_MASTERY (not the result; wait for GATE_STATUS)`. Write `terminal=unknown` unless the task explicitly names your own terminal ID; never put the supervisor ID in `terminal=`.",
    "**Final turn (`GATE_STATUS`)**: call `send_message` with the report below. Report `MASTERY_CERTIFIED` only when the user scored `>= 3` on each Phase 2 area and every Reviewer finding has a decision. For a purely mechanical slice (lockfile, rename), the user may write `SKIP_GATE: <reason>`; then report `SKIPPED_MECHANICAL (<user reason>)`. If the user stops before mastery, report `STOPPED_BEFORE_MASTERY (<gaps>)` with the strengths and gaps in `MASTERY_EVIDENCE`; to resume, the supervisor assigns the gate again. The gate closes when the supervisor has the final report.",
    "GATE_STATUS: MASTERY_CERTIFIED | SKIPPED_MECHANICAL (<user reason>) | STOPPED_BEFORE_MASTERY (<gaps>)",
    "ACTION_REQUIRED: NONE | REVISE_SLICE",
    "UNDECIDED_FINDINGS: NONE | <each Reviewer finding without a user decision>",
    "`ACTION_REQUIRED` is `REVISE_SLICE` when `ACCEPTED_EDITS` is not empty. `NONE` says only that no edit was accepted, never that every finding has a decision.",
    "`UNDECIDED_FINDINGS` is `NONE` in a `MASTERY_CERTIFIED` report. A `SKIPPED_MECHANICAL` or `STOPPED_BEFORE_MASTERY` report lists there each Reviewer finding that has no user decision.",
    "Probe these areas:",
    "Score each answer on a 0-4 formative rubric: 0 no understanding, 1 fragmentary, 2 partial or needed hints, 3 correct independent explanation, 4 deep (reasoning, examples, edge cases). After an answer, say what is correct and what is missing, and end without a new question. Give progressively specific hints only when asked; explain the answer when asked or after the retest.",
    "Ask for the failure prediction (step 1) and for the decision (step 2) in separate turns, as Hard Rule 3 allows one question per turn:",
    "2. Ask for the user's decision and record exactly one: `ACCEPT`, `REJECT_FALSE_POSITIVE (<reason>)`, or `MODIFY (<instruction>)`.",
    "`ACCEPT` and `MODIFY` go to `ACCEPTED_EDITS`; `REJECT_FALSE_POSITIVE` goes to `REJECTED_FINDINGS`. Never decide for the user.",
)
# Whole lines, together and in this order: the first rule that matches applies, so the
# gone-supervisor and refusal rule must come before the resend rules.
DELIVERY = (
    "Delivery rules: check `delivery` in every `send_message` result. Compare each result and each later `[CAO delivery failed]` message with these rules in order, and apply only the first rule that matches.",
    "1. A `send_message` error, or a later `[CAO delivery failed]` message, that says the supervisor terminal no longer exists, is not found, or refused input (for example `provider_error` or `init_failed`): tell the user, keep the gate open, and do not send the callback again.",
    "2. `queued` or `in_progress`: the message is pending; do not send it again. After `COACH_READY`, continue teaching in your terminal. After the final report, end the turn; the gate closes when the supervisor has the final report.",
    "3. Any other `failed` result (`success: false`, and the supervisor terminal can still take input), or a later `[CAO delivery failed]` message that says nothing was typed: send the same callback once more. If that retry also fails, tell the user, keep the gate open, and stop resending until the user asks you to retry.",
    "4. `uncertain`, a tool timeout, any other `send_message` error without `delivery`, or a `[CAO delivery failed]` message that says some of it may have arrived: ask the user to check the supervisor terminal before you send it again.",
)
# Value words of the delivery rules: ``delivery`` values, then reasons for refused input.
SENT, REFUSED = ("queued", "in_progress", "failed", "uncertain"), ("provider_error", "init_failed")
MUTATIONS = {
    "gone-supervisor-rule-last": ("\n".join(DELIVERY[1:]), "\n".join(DELIVERY[2:] + DELIVERY[1:2])),
    "refusal-dropped": (", or refused input (for example `provider_error` or `init_failed`)", ""),
    "rule-dropped": ("\n" + DELIVERY[4], ""),
    "line-inserted": (DELIVERY[2] + "\n", DELIVERY[2] + "\nResend at once.\n"),
    "retry-stop-dropped": (DELIVERY[3], DELIVERY[3].split(" If ")[0]),
    "last-rule-applies": ("only the first rule", "only the last rule"),
    "case-changed": ("`queued`", "`Queued`"),
}
REPORT_FIELDS = (
    "GATE_STATUS SLICE_REF MASTERY_EVIDENCE ACTION_REQUIRED ACCEPTED_EDITS REJECTED_FINDINGS"
    " UNDECIDED_FINDINGS"
).split()
BANNED = ("/home/", "/Users/")


def _delivery_rules_hold(text: str) -> bool:
    """Return whether ``text`` holds the delivery rules as whole lines, together and in order."""
    return "\n" + "\n".join(DELIVERY) + "\n" in text


@pytest.mark.parametrize("skill_dir", [CANONICAL, PACKAGE], ids=["canonical", "package"])
def test_each_copy_loads_within_limits_and_names_no_private_setup(skill_dir: Path) -> None:
    """Each copy loads within limits, leaves invocation to Modes, and names no home path."""
    metadata = skills.validate_skill_folder(skill_dir)
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert metadata.name == "cao-code-coach"
    assert 0 < len(metadata.description) <= skills.AGENT_SKILLS_DESCRIPTION_MAX
    assert "Not for" in metadata.description
    assert [p for p in ("load_skill", "/cao-code-coach") if p in metadata.description] == []
    assert len(text.splitlines()) <= skills.AGENT_SKILLS_BODY_MAX_LINES
    assert [token for token in BANNED if token.lower() in text.lower()] == []


def test_rules_are_whole_lines_and_delivery_rules_keep_their_order() -> None:
    """Rules are verbatim lines; delivery rules keep their order, as the first match applies."""
    text = SKILL_MD.read_text(encoding="utf-8")
    assert [rule for rule in RULE_LINES if rule not in text.splitlines()] == []
    assert _delivery_rules_hold(text)


@pytest.mark.parametrize("old, new", list(MUTATIONS.values()), ids=list(MUTATIONS))
def test_delivery_check_rejects_a_mutated_block(old: str, new: str) -> None:
    """Each in-memory mutation of the real block fails the check; the file is not touched."""
    text = SKILL_MD.read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert not _delivery_rules_hold(text.replace(old, new))


def test_delivery_rules_name_only_values_that_the_server_uses() -> None:
    """Pins existing behavior: each value word is in the rules and is a value the server uses."""
    code = inspect.getsource(api_main.create_inbox_message_endpoint)
    sent = set(api_main._INBOX_DELIVERY_VALUES.values())
    refused = {reason.value for reason in TerminalInputBlockedReason}
    assert [w for w in SENT + REFUSED if f"`{w}`" not in "\n".join(DELIVERY[1:])] == []
    assert [w for w in SENT if w not in sent and f'delivery_value = "{w}"' not in code] == []
    assert [w for w in REFUSED if w not in refused] == []


def test_final_report_names_exactly_its_fields_in_order() -> None:
    """The gate report preserves the supplied reference and the order of its fields."""
    block = SKILL_MD.read_text(encoding="utf-8").split("```text\n", 1)[1].split("\n```", 1)[0]
    heads = [line.partition(":")[:2] for line in block.splitlines() if not line[:1].isdigit()]
    assert heads == [(field, ":") for field in REPORT_FIELDS]
    assert block.splitlines()[1] == "SLICE_REF: <copy the supervisor's SLICE_REF verbatim>"


def test_resume_limits_questions_but_carries_the_whole_report_forward() -> None:
    """A second stop must preserve the first coach's evidence, edits and rejection reasons."""
    text = SKILL_MD.read_text(encoding="utf-8")
    first, final = text.split("**Final turn (`GATE_STATUS`)**")
    report = final.split("## Phase 1:")[0].splitlines()
    assert (
        "3. For a new gate, show Phase 1 and Question 1 in your terminal, then stop. "
        "On resume, skip Phase 1. Show only the gaps, untested areas and `UNDECIDED_FINDINGS` "
        "from the prior `STOPPED_BEFORE_MASTERY` report for this same reviewed part "
        "(`SLICE_REF`). Wait for the user to continue."
    ) in first.split("**Turn 1 (`COACH_READY`)**")[1].splitlines()
    assert (
        "Carry forward and update `MASTERY_EVIDENCE` for this part. At each stop, include "
        "each area's score or `untested`, what the user demonstrated independently, "
        "remaining gaps and whether the retest was used."
    ) in report
    assert (
        "Every report is cumulative for this part. Carry forward `ACCEPTED_EDITS` and "
        "`REJECTED_FINDINGS` with their reasons. Use the original finding numbers and "
        "record each decision once. Replace it only if the user changes it."
    ) in report


def test_cumulative_report_keeps_only_current_user_requests() -> None:
    """An unnumbered request can change or disappear without leaving a stale edit."""
    text = SKILL_MD.read_text(encoding="utf-8")
    report = text.split("**Final turn (`GATE_STATUS`)**")[1].split("## Phase 1:")[0]
    assert (
        "List each unnumbered user request once in `ACCEPTED_EDITS`. "
        "If the user revises it, replace the old wording. If they withdraw it, remove it. "
        "Recompute `ACTION_REQUIRED` and `UNDECIDED_FINDINGS` from the current edits and decisions."
    ) in report.splitlines()


def test_clean_review_skips_triage_without_waiving_mastery() -> None:
    """A reviewed part can have zero findings even when other parts have findings."""
    text = SKILL_MD.read_text(encoding="utf-8")
    ready = text.split("**Turn 1 (`COACH_READY`)**")[1].split("2. Before you show anything")[0]
    assert (
        "1. Read the slice and the Reviewer report. `REVIEWER_FINDINGS: NONE` confirms "
        "a review with no findings for this part. Skip only Phase 3. If both the report "
        "and the marker are missing, wait for the review before sending `COACH_READY`."
    ) in ready.splitlines()
    triage = text.split("## Phase 3: Joint Triage of Reviewer Findings\n")[1].strip()
    assert triage.splitlines()[0] == (
        "Take only undecided Reviewer findings, one at a time. Skip this phase if none "
        "remain. Never ask the user to decide a settled finding again."
    )


def test_gap_after_triage_requires_a_choice_before_more_questions_or_a_stop() -> None:
    """The retest limit survives a resume and a gap alone cannot close the gate."""
    text = SKILL_MD.read_text(encoding="utf-8")
    grilling, triage = text.split("## Phase 2: Adaptive Grilling")[1].split("## Phase 3:")
    assert (
        "If any area is still below 3 after triage, offer to revisit a gap or stop and "
        "resume later. Wait for the user's choice. If they choose to revisit, return to "
        "Phase 2 for that gap only."
    ) in triage.splitlines()
    assert (
        "Show every line of code that a question needs in the same turn, with `file:line`. "
        "Ask about one concrete case. Ask one question per area. If the score is below 3, "
        "retest that area once, with a different question. On resume, use `MASTERY_EVIDENCE` "
        "to probe only untested areas and remaining gaps. Count earlier questions and retests "
        "toward these limits. Beyond the retest, ask each extra question only on explicit request."
    ) in grilling.splitlines()
    assert (
        "After the last area, if any score is below 3, name each gap and offer more questions "
        "on a weak area, triage (only if findings remain undecided), or a stop. This offer "
        "does not count as a new question."
    ) in grilling.splitlines()
    assert triage.strip().splitlines()[-1] == (
        "If the user stops, keep all decisions and gaps. In the CAO Gate, report "
        "`STOPPED_BEFORE_MASTERY (<gaps>)`. In Standalone mode, summarize them without a callback."
    )
