"""Provider-aware dispatch for answers to interactive terminal prompts."""

import time
from typing import Callable, Dict, Optional

MAX_USER_PROMPT_ANSWER_LENGTH = 4000


def validate_answer(answer: str) -> Optional[str]:
    if not answer.strip():
        return "answer must not be empty"
    if len(answer) > MAX_USER_PROMPT_ANSWER_LENGTH:
        return f"answer must be {MAX_USER_PROMPT_ANSWER_LENGTH} characters or fewer"
    return None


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
