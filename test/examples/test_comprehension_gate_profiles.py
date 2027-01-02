"""Contract tests for the ``examples/basics/comprehension-gate`` profiles and README."""

import re
from pathlib import Path

import pytest

from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.utils.agent_profiles import parse_agent_profile_text
from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "basics" / "comprehension-gate"
SKILL_MD = REPO / "skills" / "cao-code-coach" / "SKILL.md"
AGENT_STORE = REPO / "src" / "cli_agent_orchestrator" / "agent_store"
COACH = "comprehension_gate_coach"
ROLES = {COACH: "reviewer", "comprehension_gate_supervisor": "supervisor"}
INSTALL = "uv run cao install examples/basics/comprehension-gate/{}.md --provider $PROVIDER"
PERSONAL_PATH = re.compile(r"/(?:home|Users)/")
PINNED = {
    f"{COACH}.md": (
        "You teach the user one small, reviewed code slice so that they can explain, trace, and defend it without help. You never change code, and you never decide for the user.",
        'Call `load_skill(name="cao-code-coach")` first, and follow that skill for the whole gate. If `load_skill` fails, tell the user that the skill is missing and stop: do not coach from memory.',
        "7. Never reach the network with any tool: no web fetch, web search, download, or network command.",
        "Send `COACH_READY` before you show anything. Report `MASTERY_CERTIFIED` only when the user scored `>= 3` on each of the four Phase 2 areas and decided every Reviewer finding as `ACCEPT`, `REJECT_FALSE_POSITIVE`, or `MODIFY`.",
        "If the slice has more than about 120 changed code lines, ask the user, instead of Question 1, to split it into parts. Then report `STOPPED_BEFORE_MASTERY (slice too large: <the user's split>)`.",
        "If the user writes `SKIP_GATE: <reason>` for a purely mechanical slice, report `SKIPPED_MECHANICAL (<reason>)`.",
        "If a gap remains after triage, offer to revisit it or stop and resume later. Wait for the user's choice. If the user stops before mastery, report `STOPPED_BEFORE_MASTERY (<gaps>)`.",
        "Copy the supplied `SLICE_REF` verbatim. On resume, carry this part's evidence, current accepted edits and rejection reasons into the cumulative report. Use the user's latest wording for each request and omit withdrawn requests.",
        "In a `SKIPPED_MECHANICAL` or `STOPPED_BEFORE_MASTERY` report, list each Reviewer finding without a user decision in `UNDECIDED_FINDINGS`.",
        "1. Phase 1: on a new gate, show a 30-second map of the current state, then ask Question 1. On resume, show only the gaps, untested areas and undecided findings, then wait for the user to continue.",
        "2. Phase 2: probe the execution trace, the caller blast radius, failure and edge behavior, and the boss defense. On resume, probe only gaps and untested areas. Count earlier questions and retests. Ask beyond one retest per area only on explicit request.",
        "3. Phase 3: take only undecided findings one at a time. Skip triage for `REVIEWER_FINDINGS: NONE` or when all findings have decisions.",
    ),
    "comprehension_gate_supervisor.md": (
        "2. Assign the slice to `developer`. When it reports, assign the Round-1 review of the slice to `reviewer`. In every review round, also for a re-review in step 7, ask `reviewer` for an overall verdict, and for the severity of each finding and whether it is blocking. If `reviewer` omits one of these, ask `reviewer` for the missing part before you open a gate, route a finding, or start the next slice.",
        "3. When the Round-1 review arrives, assign `comprehension_gate_coach` with a `SLICE_REF` (a diff file, or files with line ranges), the Round-1 review report, and your own terminal ID. If the finished slice has more than about 120 changed code lines, split it into several gates, one active gate at a time: put each Reviewer finding in exactly one gate, and send only the findings of that gate.",
        "Give every gate a distinct `SLICE_REF` and keep the original finding numbers. Send `REVIEWER_FINDINGS: NONE` if the review found nothing for that gate.",
        "4. Do not forward Round-1 Reviewer edit requests to `developer` and do not start the next slice until every gate of the slice is certified (`MASTERY_CERTIFIED`), skipped (`SKIPPED_MECHANICAL`), or waived by the user.",
        "5. On `STOPPED_BEFORE_MASTERY`, route nothing yet and do not continue as if the user were certified:",
        "- If the reason is `slice too large`, replace that gate with the user's split. If the previous coach terminal still exists, call `delete_terminal` on it first. Follow step 3 for each part, one gate at a time, with each Round-1 finding of the replaced gate in exactly one part.",
        "- For any other reason, ask the user in this chat whether to waive the gate or to resume it. To resume, call `delete_terminal` on the old coach terminal if it still exists. Assign `comprehension_gate_coach` again with the same step 3 inputs and this part's latest cumulative `STOPPED_BEFORE_MASTERY` report. Start fresh only if this part has no valid report.",
        "6. After `MASTERY_CERTIFIED`, `SKIPPED_MECHANICAL`, or a waiver (in a split, only after every part is certified, skipped, or waived), route the slice:",
        "- For each part, use only its latest valid cumulative `GATE_STATUS` report, even on waiver. It replaces all earlier reports for that part, including user requests. If the part has no valid report, put all its findings in `UNDECIDED_FINDINGS` and assume no edits or rejections. Route each edit once.",
        "- Forward `ACCEPTED_EDITS` and every blocking `UNDECIDED_FINDINGS` entry to `developer`, and report every non-blocking `UNDECIDED_FINDINGS` entry to the user. When you send the revised slice back to `reviewer`, include the `REJECT_FALSE_POSITIVE` reasons from `REJECTED_FINDINGS`.",
        "- If nothing goes to `developer` (no `ACCEPTED_EDITS` and no blocking `UNDECIDED_FINDINGS`) and a Round-1 blocking finding is marked `REJECT_FALSE_POSITIVE`, send every `REJECT_FALSE_POSITIVE` reason and the unchanged slice to `reviewer` at once; this re-verdict counts as a review round under step 7. If `reviewer` approves with no open blocking finding, start the next slice or finish. If `reviewer` keeps a rejected blocking finding, stop and ask the user whether to send it to `developer` (continuing in step 7) or accept the risk and go on.",
        "- If nothing goes to `developer` and only non-blocking findings are marked `REJECT_FALSE_POSITIVE`, send their reasons to `reviewer` before you go on, also on the last slice. This is a notification: do not ask for a new verdict or wait for one. Then start the next slice, or finish after the last one.",
        "- Otherwise (nothing to revise and no `REJECT_FALSE_POSITIVE` reason to send), start the next slice.",
        "7. Assign `comprehension_gate_coach` only in Round 1 of a slice: once for each gate, and again if the user resumes a stopped gate. For Round 2 and later on the same slice, start no new coach. When `developer` reports a revision, give the user that report and ask the user in this chat to confirm the revision, but do not explain or review the code yourself. After the answer, always send the revision back to `reviewer` for re-review, with each objection of the user as a finding to check.",
        "- If `reviewer` approves with no open blocking finding, start the next slice.",
        "- If a blocking finding is still open after 3 review rounds of one slice, stop without dispatching another revision and report the open findings to the user.",
        "- Otherwise (in Round 2, when a blocking finding is still open): if the user marked that finding `REJECT_FALSE_POSITIVE`, ask the user before you send it to `developer`; forward every other open blocking finding to `developer`.",
        "- Name your own `CAO_TERMINAL_ID` in the coach task only as the `receiver_id` for the coach callbacks, never as the terminal ID of the coach.",
        "- On `COACH_READY`, take the terminal ID of the active coach from the `terminal_id` of your `assign` result, or from the `[Message from terminal <id>. ...]` line that CAO adds to a delivered message, also when `COACH_READY` says `terminal=unknown`. Tell the user this ID, direct them to that coach window, and end your turn. `COACH_READY` is not the result: keep waiting for the matching final `GATE_STATUS` report.",
        "- Accept at most one `GATE_STATUS` report per assigned coach terminal, and only when the `[Message from terminal <id>. ...]` line names the active `comprehension_gate_coach` terminal and its `SLICE_REF` matches the open gate. Ignore a late report from a waived or closed gate.",
        "- The delivered `COACH_READY` ends CAO's wait for the coach reply, so no `[CAO worker ended]` notice arrives if the coach terminal closes early. If you or the user confirm that the active coach terminal has ended or is gone before `GATE_STATUS`, treat the attempt as `STOPPED_BEFORE_MASTERY`. Keep the last valid report for this part unchanged. The failed attempt adds no decisions or evidence. Without a prior report, every finding is undecided.",
        "- If the user waives an open gate in this chat before its `GATE_STATUS` report, call `delete_terminal` on the `comprehension_gate_coach` terminal if it still exists. If the user waives the whole slice, also open no gate for the remaining parts. Apply step 6 to all parts, including waived ones.",
    ),
    "README.md": (
        "- The coach reports one of three `GATE_STATUS` results to the supervisor: `MASTERY_CERTIFIED`, `SKIPPED_MECHANICAL` (you skip a purely mechanical slice), or `STOPPED_BEFORE_MASTERY` (you stop or the slice is too large).",
        "- A clone of this repository that contains this example, and `uv`. Run every `cao` command below with `uv run`, from the root of this clone. Then the server seeds the bundled `cao-code-coach` skill from this checkout, not from an older global `cao` install that can lack the skill.",
        "- Keep `CAO_ENABLE_SENDER_ID_INJECTION` at its default (`true`), so `send_message` includes the `[Message from terminal <id>. ...]` line that `comprehension_gate_supervisor` checks on `GATE_STATUS` callbacks.",
        "uv sync",
        'CAO_HOME_DIR="$(mktemp -d)" && export CAO_HOME_DIR && echo "$CAO_HOME_DIR" && uv run cao-server',
        "export CAO_HOME_DIR=<the path that the first terminal printed>",
        "uv run cao skills list",
        "uv run cao profile list",
        "PROVIDER=claude_code",
        "The skill list must show `cao-code-coach`. If it does not, `comprehension_gate_coach` stops at its first step.",
        "In the profile list, `SOURCE` must be `built-in` for `developer` and for `reviewer`. If it is not, a profile of your own replaces the built-in one: stop, and resolve the conflict before you launch. If `SOURCE` is `kiro`, the profile comes from `~/.kiro/agents`: `uv run cao config set agents.disabled_dirs '[\"~/.kiro/agents\"]'` turns off that folder in this CAO home only. Then list the profiles again.",
        'PROJECT="$(cd <your-project> && pwd)" &&',
        'uv run cao launch --agents comprehension_gate_supervisor --provider $PROVIDER --working-directory "$PROJECT" --session-name cao-comprehension-gate',
        "The `&&` stops the launch if `cd` fails, so the agents never start in this clone. If a tmux session named `cao-comprehension-gate` already exists, the launch fails: pick an unused name that starts with `cao-`, and use it in `--session-name` here and in Clean up step 1.",
        '1. When the coach is ready, the supervisor gives you the terminal ID of the active coach. Press `Ctrl+b`, then `w`, and select the `comprehension_gate_coach-` window. If more than one `comprehension_gate_coach-` window exists, press `Ctrl+b`, then `:`, and enter `list-windows -F "#{window_name} #{@cao_terminal_id}"` to find the window with this ID: the window name does not contain it. `q` closes the list.',
        "2. Answer each question in your own words. After each feedback turn, reply `continue` to get the next question. The coach certifies you only at a score of 3 or more in each of its 4 areas.",
        "3. Decide each open Reviewer finding: `ACCEPT`, `REJECT_FALSE_POSITIVE`, or `MODIFY`. If the review found nothing for this part, the coach skips triage. If a gap remains after triage, choose to revisit it or stop and resume later.",
        "- On `MASTERY_CERTIFIED` or `SKIPPED_MECHANICAL`, the supervisor routes your decisions and continues. In a split, it first opens the gates of the remaining parts.",
        "- On `STOPPED_BEFORE_MASTERY`, the supervisor routes nothing yet. For `slice too large`, it opens one gate for each part of the split that you gave the coach, one after the other. For any other reason, it waits until you tell it in the supervisor window to resume the gate with a new coach, or to waive the gate.",
        "On resume, the new coach asks only about remaining gaps, untested areas and findings without a reported decision for this part. If a coach exits without a report, the last report for this part still applies.",
        "- To waive the gate, type `I waive the gate for this slice.` in the supervisor window. The supervisor closes the open coach with `delete_terminal` and opens no gate for the remaining parts of a split. It sends each blocking finding without a reported decision to `developer`, and reports the other undecided findings to you.",
        "1. Detach from tmux (`Ctrl+b`, then `d`). Then, in the second terminal, stop the session that your own launch in step 3 of [Run it](#run-it) created. If you picked another name there, use it in place of `cao-comprehension-gate`. Never stop a name whose launch failed because it was already in use. If no launch succeeded, skip this step.",
        "uv run cao shutdown --session cao-comprehension-gate",
        "Take the name from your own launch command, not from `cao session list`: that list shows every `cao-` tmux session on this machine, also those of another CAO server.",
        'rm -rf -- "${CAO_HOME_DIR:?}"',
        "See [Tool Restrictions](../tool-restrictions/README.md) and [Provider Enforcement](../../../docs/tool-restrictions.md#provider-enforcement).",
    ),
}


def _read(name: str) -> str:
    """Return the text of one file of the example.

    :param name: File name in the example folder.
    :returns: Text of the file.
    """
    return (EXAMPLE / name).read_text(encoding="utf-8")


def _skill_block(first: str) -> str:
    """Return the skill lines from the one that starts with ``first`` to the next blank line.

    :param first: Start of the first line of the block.
    :returns: The block without its final newline.
    """
    text = SKILL_MD.read_text(encoding="utf-8")
    start = text.index("\n" + first) + 1
    return text[start : text.index("\n\n", start)]


def _section(text: str, heading: str) -> str:
    """Return the body of the ``## heading`` section of ``text``.

    :param text: Markdown text.
    :param heading: Heading text without the ``##`` prefix.
    :returns: Text between this heading and the next ``##`` heading.
    """
    return text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


@pytest.mark.parametrize("name, role", list(ROLES.items()))
def test_profile_parses_with_its_role_provider_and_cao_server(name: str, role: str) -> None:
    """Each profile parses, is named after its file, targets Claude Code, and has the CAO server.

    :param name: Profile name, which is also its file stem.
    :param role: Role that the profile must declare.
    """
    profile = parse_agent_profile_text(_read(f"{name}.md"), name)
    assert (profile.name, profile.role) == (name, role)
    assert profile.provider == ProviderType.CLAUDE_CODE.value
    assert "cao-mcp-server" in (profile.mcpServers or {})


def test_coach_resolves_to_the_read_only_reviewer_default() -> None:
    """With no ``allowedTools`` override, the coach gets no shell and no file writes."""
    profile = parse_agent_profile_text(_read(f"{COACH}.md"), COACH)
    servers = list(profile.mcpServers or {})
    assert profile.allowedTools is None
    tools = resolve_allowed_tools(profile.allowedTools, profile.role, servers)
    assert sorted(tools) == ["@builtin", "@cao-mcp-server", "fs_list", "fs_read"]


def test_coach_repeats_the_skill_hard_rules_and_delivery_rules() -> None:
    """The coach holds both skill blocks line for line, so the two cannot drift apart."""
    hard, delivery = _skill_block("1. Strictly read-only"), _skill_block("Delivery rules:")
    assert (len(hard.splitlines()), len(delivery.splitlines())) == (6, 5)
    coach = _read(f"{COACH}.md")
    assert "\n" + hard + "\n" in coach and "\n" + delivery + "\n" in coach


@pytest.mark.parametrize("name", list(PINNED))
def test_file_keeps_its_pinned_lines_in_order_and_names_no_personal_path(name: str) -> None:
    """Each pin stays a whole line in document order, and no file names a home folder.

    :param name: File name in the example folder, and key of ``PINNED``.
    """
    lines = [line.strip() for line in _read(name).splitlines()]
    assert [pin for pin in PINNED[name] if pin not in lines] == []
    positions = [lines.index(pin) for pin in PINNED[name]]
    assert positions == sorted(positions)
    assert not PERSONAL_PATH.search(_read(name))


def test_every_worker_is_an_assign_target_and_every_profile_is_installed() -> None:
    """Roster bullets cannot hide a wrong ``assign`` target or a profile that nobody installs."""
    supervisor, readme = _read("comprehension_gate_supervisor.md"), _read("README.md")
    workers = set(re.findall(r"^- `(\w+)`", _section(supervisor, "Workers"), re.M))
    assert workers == {"developer", "reviewer", COACH}
    loop = _section(supervisor, "Slice Loop")
    assert workers <= set(re.findall(r"\bassign\b[^`\n.]*`(\w+)`", loop, re.I))
    for name in workers | set(ROLES):
        assert (AGENT_STORE / f"{name}.md").is_file() or INSTALL.format(name) in readme


def test_readme_flow_diagram_fits_80_columns() -> None:
    """The ASCII flow diagram stays readable in an 80-column terminal."""
    diagram = _read("README.md").split("```text\n", 1)[1].split("```", 1)[0]
    assert max(len(line) for line in diagram.splitlines()) <= 80
