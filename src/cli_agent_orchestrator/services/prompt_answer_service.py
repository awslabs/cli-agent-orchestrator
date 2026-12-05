"""Provider-aware dispatch for answers to interactive terminal prompts."""

import re
import time
from typing import Callable, Dict, Optional

MAX_USER_PROMPT_ANSWER_LENGTH = 4000
HERMES_CHIP_PATTERN = (
    r"(?m)^[^\S\n]*(?:[│┃|][^\S\n]*)?(?:[❯›>][^\S\n]*)?([1-4])[.)][^\S\n]+(?![^\S\n]|Other \(type )"
)
HERMES_CURSOR_PATTERN = r"(?m)^[^\S\n]*(?:[│┃|][^\S\n]*)?[❯›>][^\S\n]*([1-4])[.)][^\S\n]+"
_HERMES_CLARIFY_MARKERS = (
    "Hermes needs your input",
    "Other (type your answer)",
    "Other (type below)",
    "↑/↓ to select",
)
_CURSOR_MOVEMENT = re.compile(r"\x1b(?:\[[0-9;?]*[ABCDHf]|[78])")


class UnsupportedPromptAnswerError(ValueError):
    pass


class UnknownPromptCursorError(ValueError):
    pass


def validate_answer(answer: str) -> Optional[str]:
    if not answer.strip():
        return "answer must not be empty"
    if len(answer) > MAX_USER_PROMPT_ANSWER_LENGTH:
        return f"answer must be {MAX_USER_PROMPT_ANSWER_LENGTH} characters or fewer"
    return None


def _hermes_clarify_block(clean_output: str, clarify: int) -> str:
    start = clean_output.rfind("Hermes needs your input")
    block = (
        clean_output[start:] if start >= 0 else "\n".join(clean_output[:clarify].splitlines()[-18:])
    )
    tail = block[-32768:]
    if len(block) > 32768:
        tail = tail.partition("\n")[2]
    return "\n".join(line if len(line) <= 256 else "" for line in tail.splitlines())


def prompt_chip_answers(provider: str, output: str) -> list[str]:
    if provider == "hermes":
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        output = strip_terminal_escapes(output)
        clarify = max(output.rfind(marker) for marker in _HERMES_CLARIFY_MARKERS)
        approval = max(
            output.rfind(marker)
            for marker in (
                "[o]nce",
                "Choice [o/s/D]:",
                "Choice [o/s/a/D]:",
            )
        )
        if approval > clarify:
            return ["o"]
        if clarify >= 0:
            block = _hermes_clarify_block(output, clarify)
            rows = {int(match.group(1)) for match in re.finditer(HERMES_CHIP_PATTERN, block)}
            return [str(index) for index in range(1, 5) if set(range(1, index + 1)) <= rows]
    if (
        provider == "codex"
        and "Press enter to confirm or esc to cancel" in output
        and "Yes, proceed (y)" in output
        and "No, and tell Codex what to do differently (esc)" in output
    ):
        from cli_agent_orchestrator.providers.codex import _has_approval_prompt_in_bottom
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        clean_output = strip_terminal_escapes(output).rstrip()
        if not _has_approval_prompt_in_bottom(clean_output):
            return []
        answers = ["y", "n"]
        from cli_agent_orchestrator.providers.codex import APPROVAL_MENU_CURSOR_PATTERN

        anchors = list(re.finditer(APPROVAL_MENU_CURSOR_PATTERN, clean_output, re.MULTILINE))
        modal = clean_output[anchors[-1].start() :] if anchors else ""
        if any(
            "2. Yes, and don't ask again" in line and "(p)" in line for line in modal.splitlines()
        ):
            answers.append("p")
        return answers
    return []


def dispatch_http_prompt_chip(
    terminal_id: str,
    answer: str,
    provider: str,
    output: str,
    send_key: Callable[[str], None],
    paste_answer: Callable[[str], None],
) -> Dict[str, object]:
    if answer not in prompt_chip_answers(provider, output):
        raise UnsupportedPromptAnswerError("unsupported_prompt_answer")
    if provider == "codex":
        send_key({"y": "y", "p": "p", "n": "Escape"}[answer])
    elif provider == "hermes" and answer.isdigit():
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        clean_output = strip_terminal_escapes(output)
        clarify = max(clean_output.rfind(marker) for marker in _HERMES_CLARIFY_MARKERS)
        block = _hermes_clarify_block(clean_output, clarify)
        cursors = re.findall(HERMES_CURSOR_PATTERN, block)
        if len(cursors) != 1 or cursors[0] not in prompt_chip_answers(provider, output):
            raise UnknownPromptCursorError(
                "Cannot verify the Hermes picker cursor; open the live terminal"
            )
        start = output.rfind("Hermes needs your input")
        raw_block = output[start:] if start >= 0 else output[-32768:]
        raw_lines = raw_block[-32768:].splitlines()
        cursor_lines = [
            index
            for index, line in enumerate(raw_lines)
            if re.search(HERMES_CURSOR_PATTERN, strip_terminal_escapes(line))
        ]
        after_cursor = raw_lines[cursor_lines[0] + 1 :] if len(cursor_lines) == 1 else []
        ambiguous = bool(cursor_lines and _CURSOR_MOVEMENT.search(raw_lines[cursor_lines[0]]))
        for line in after_cursor:
            footer_cursor = strip_terminal_escapes(line).strip() == "? ❯"
            if _CURSOR_MOVEMENT.search(line) or (not footer_cursor and re.search(r"[❯›>]", line)):
                ambiguous = True
                break
        if len(cursor_lines) != 1 or ambiguous:
            raise UnknownPromptCursorError(
                "Cannot verify the Hermes picker cursor; open the live terminal"
            )
        offset = int(answer) - int(cursors[0])
        for _ in range(abs(offset)):
            send_key("Down" if offset > 0 else "Up")
            time.sleep(0.05)
        send_key("Enter")
    else:
        paste_answer(answer)
    return {"success": True, "terminal_id": terminal_id, "message": "Prompt answer delivered."}


def dispatch_prompt_answer(
    terminal_id: str,
    answer: str,
    provider: str,
    read_output: Callable[[], str],
    send_key: Callable[[str], None],
    paste_answer: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, object]:
    if provider == "hermes":
        output = read_output()
        if any(
            marker in output
            for marker in (
                "Hermes needs your input",
                "Other (type your answer)",
                "Other (type below)",
                "↑/↓ to select",
            )
        ):
            stripped_answer = answer.strip()
            if stripped_answer.isdigit() and 1 <= int(stripped_answer) <= 4:
                selected_index = int(stripped_answer)
                for _ in range(selected_index - 1):
                    send_key("Down")
                    sleep(0.05)
                send_key("Enter")
                message = f"Hermes clarify option {selected_index} selected."
            else:
                for _ in range(3):
                    send_key("Down")
                    sleep(0.05)
                send_key("Enter")
                sleep(0.2)
                paste_answer(answer)
                message = "Hermes clarify custom answer delivered."
            return {"success": True, "terminal_id": terminal_id, "message": message}

    paste_answer(answer)
    return {
        "success": True,
        "terminal_id": terminal_id,
        "message": "User prompt answer delivered.",
    }
