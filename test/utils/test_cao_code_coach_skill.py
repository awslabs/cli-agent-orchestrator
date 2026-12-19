"""Contract tests for the bundled ``cao-code-coach`` skill.

Its rules are pinned as whole, case-sensitive lines, and the delivery-rule check runs
against in-memory mutations of the real text, so that it cannot pass vacuously.
"""

from pathlib import Path

import pytest

from cli_agent_orchestrator.utils import skills

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL = REPO_ROOT / "skills" / "cao-code-coach"
PACKAGE = REPO_ROOT / "src" / "cli_agent_orchestrator" / "skills" / "cao-code-coach"
SKILL_MD = CANONICAL / "SKILL.md"
# Each a whole line of the skill: a reworded rule, or one with an added exception, fails.
RULE_LINES = (
    "1. Strictly read-only: never edit, write, move, or delete repository files, and never run mutating shell commands (file writes, installs, `git commit`, `git checkout`, network calls).",
    "2. Call only two CAO MCP tools: `load_skill`, to load a skill, and `send_message`, only for the two logical CAO callbacks. Every other CAO MCP tool is forbidden, including `memory_*`, `store_lesson`, `report_outcome`, `update_metadata`, `delete_terminal`, `assign*`, `handoff`, `workflow_*`, and `emit_ui`.",
    "3. Ask strictly one question per turn, then stop. A partial answer, reflection, or clarification request does not permit a new question: reply to it and stop. Ask the next question only when the user asks to continue.",
    '4. Never accept a bare "I get it", a self-rating, or an agent-written answer as mastery evidence. Certify only the user\'s own reasoning at score `>= 3` on each Phase 2 area.',
    "2. Before you show anything, call `send_message` with `COACH_READY | terminal=<CAO_TERMINAL_ID> | slice=<ref> | status=WAITING_FOR_USER_MASTERY`. Write `terminal=unknown` unless the task explicitly names your own terminal ID; never put the supervisor ID in `terminal=`.",
    "**Final turn (`MASTERY_CERTIFIED`)**: call `send_message` with the report below only when the user scored `>= 3` on each Phase 2 area and every Reviewer finding has a decision. Keep the gate open until the supervisor's receipt of the final report closes it. For a purely mechanical slice (lockfile, rename), the user may write `SKIP_GATE: <reason>`; then report `SKIPPED_MECHANICAL (<user reason>)`. If the user stops before mastery, summarize strengths and gaps, send nothing, and leave the gate open.",
    "GATE_STATUS: MASTERY_CERTIFIED | SKIPPED_MECHANICAL (<user reason>)",
    "ACTION_REQUIRED: NONE | REVISE_SLICE",
    "2. Ask for the user's decision and record exactly one: `ACCEPT`, `REJECT_FALSE_POSITIVE (<reason>)`, or `MODIFY (<instruction>)`.",
    "`ACCEPT` and `MODIFY` go to `ACCEPTED_EDITS`; `REJECT_FALSE_POSITIVE` goes to `REJECTED_FINDINGS`. Never decide for the user.",
)
# Whole lines, together and in this order: the first rule that matches applies, so the
# gone-supervisor and refusal rule must come before the resend rules.
DELIVERY = (
    "Delivery rules: check `delivery` in every `send_message` result. Compare each result and each later `[CAO delivery failed]` message with these rules in order, and apply only the first rule that matches.",
    "1. A `send_message` error, or a later `[CAO delivery failed]` message, that says the supervisor terminal no longer exists, is not found, or refused input (for example `provider_error` or `init_failed`): tell the user, keep the gate open, and do not send the callback again.",
    "2. `queued` or `in_progress`: the message is pending; do not send it again. After `COACH_READY`, continue teaching in your terminal. After the final report, end the turn and keep the gate open until the supervisor's receipt closes it.",
    "3. Any other `failed` result (`success: false`, and the supervisor terminal can still take input), or a later `[CAO delivery failed]` message that says nothing was typed: send the same callback once more. If that retry also fails, tell the user, keep the gate open, and stop resending until the user asks you to retry.",
    "4. `uncertain`, a tool timeout, any other `send_message` error without `delivery`, or a `[CAO delivery failed]` message that says some of it may have arrived: ask the user to check the supervisor terminal before you send it again.",
)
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
).split()
BANNED = ("/home/", "/Users/")


def _delivery_rules_hold(text: str) -> bool:
    """Return whether ``text`` holds the delivery rules as whole lines, together and in order."""
    return "\n" + "\n".join(DELIVERY) + "\n" in text


@pytest.mark.parametrize("skill_dir", [CANONICAL, PACKAGE], ids=["canonical", "package"])
def test_each_copy_loads_within_limits_and_names_no_private_setup(skill_dir: Path) -> None:
    """Each copy loads in CAO, fits the Agent Skills limits, and names no personal home path."""
    metadata = skills.validate_skill_folder(skill_dir)
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert metadata.name == "cao-code-coach"
    assert 0 < len(metadata.description) <= skills.AGENT_SKILLS_DESCRIPTION_MAX
    assert "Not for" in metadata.description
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


def test_final_report_names_exactly_the_six_fields_in_order() -> None:
    """The final report block names exactly these fields, in order, each followed by a colon."""
    block = SKILL_MD.read_text(encoding="utf-8").split("```text\n", 1)[1].split("\n```", 1)[0]
    heads = [line.partition(":")[:2] for line in block.splitlines() if not line[:1].isdigit()]
    assert heads == [(field, ":") for field in REPORT_FIELDS]
