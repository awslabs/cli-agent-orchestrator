"""Provider-aware dispatch for answers to interactive terminal prompts."""

import re
import time
from typing import Callable, Dict, Optional

MAX_USER_PROMPT_ANSWER_LENGTH = 4000
_HERMES_CLARIFY_MARKERS = (
    "Hermes needs your input",
    "Other (type your answer)",
    "Other (type below)",
    "↑/↓ to select",
)


class UnsupportedPromptAnswerError(ValueError):
    pass


class HermesNumberedAnswerUnavailableError(ValueError):
    pass


def validate_answer(answer: str) -> Optional[str]:
    if not answer.strip():
        return "answer must not be empty"
    if len(answer) > MAX_USER_PROMPT_ANSWER_LENGTH:
        return f"answer must be {MAX_USER_PROMPT_ANSWER_LENGTH} characters or fewer"
    return None


def prompt_chip_answers(provider: str, output: str) -> list[str]:
    if provider == "hermes":
        from cli_agent_orchestrator.providers.hermes import _WAITING_BOTTOM_LINES
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        window_lines = "\n".join(
            line for line in strip_terminal_escapes(output).splitlines()[-30:] if line.strip()
        ).splitlines()[-_WAITING_BOTTOM_LINES:]
        window = "\n".join(window_lines)
        clarify = max(window.rfind(marker) for marker in _HERMES_CLARIFY_MARKERS)
        approval = max(
            window.rfind(marker)
            for marker in (
                "[o]nce",
                "Choice [o/s/D]:",
                "Choice [o/s/a/D]:",
            )
        )
        yes_no = max(
            (
                match.start()
                for match in re.finditer(
                    r"^.*(?:\by/n\b|\byes/no\b)",
                    window,
                    re.IGNORECASE | re.MULTILINE,
                )
            ),
            default=-1,
        )
        answered = max(
            (match.start() for match in re.finditer(r"Choice \[o/s(?:/a)?/D\]:[ \t]*\S", window)),
            default=-1,
        )
        if approval > max(clarify, yes_no, answered):
            return ["o"]
    if provider == "codex":
        from cli_agent_orchestrator.providers.codex import _has_approval_prompt_in_bottom
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        clean_output = strip_terminal_escapes(output).rstrip()
        if not (
            "Press enter to confirm or esc to cancel" in clean_output
            and "Yes, proceed (y)" in clean_output
            and "No, and tell Codex what to do differently (esc)" in clean_output
            and _has_approval_prompt_in_bottom(clean_output)
        ):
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
    if provider == "hermes" and answer in {"1", "2", "3", "4"}:
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        clean_output = strip_terminal_escapes(output)
        if max(clean_output.rfind(marker) for marker in _HERMES_CLARIFY_MARKERS) > max(
            clean_output.rfind(marker)
            for marker in ("[o]nce", "Choice [o/s/D]:", "Choice [o/s/a/D]:")
        ):
            raise HermesNumberedAnswerUnavailableError(
                "Answering numbered Hermes prompts from the phone is not available yet; "
                "use the arrow keys and Enter, or open the live terminal."
            )
    if answer not in prompt_chip_answers(provider, output):
        raise UnsupportedPromptAnswerError("unsupported_prompt_answer")
    if provider == "codex":
        send_key({"y": "y", "p": "p", "n": "Escape"}[answer])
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
