"""Provider-aware dispatch for answers to interactive terminal prompts."""

import time
from typing import Callable, Dict, Optional

MAX_USER_PROMPT_ANSWER_LENGTH = 4000


class UnsupportedPromptAnswerError(ValueError):
    pass


def validate_answer(answer: str) -> Optional[str]:
    if not answer.strip():
        return "answer must not be empty"
    if len(answer) > MAX_USER_PROMPT_ANSWER_LENGTH:
        return f"answer must be {MAX_USER_PROMPT_ANSWER_LENGTH} characters or fewer"
    return None


def prompt_chip_answers(provider: str, output: str) -> list[str]:
    if provider == "hermes":
        if any(
            marker in output
            for marker in (
                "Hermes needs your input",
                "Other (type your answer)",
                "Other (type below)",
                "↑/↓ to select",
            )
        ):
            return ["1", "2", "3", "4"]
        if "[o]nce" in output or "Choice [o/s/D]:" in output:
            return ["o"]
    if (
        provider == "codex"
        and "Press enter to confirm or esc to cancel" in output
        and "Yes, proceed (y)" in output
        and "No, and tell Codex what to do differently (esc)" in output
    ):
        from cli_agent_orchestrator.providers.codex import _has_approval_prompt_in_bottom
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        if not _has_approval_prompt_in_bottom(strip_terminal_escapes(output).rstrip()):
            return []
        answers = ["y", "n"]
        if any(
            "2. Yes, and don't ask again" in line and "(p)" in line for line in output.splitlines()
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
        for _ in range(int(answer) - 1):
            send_key("Down")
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
