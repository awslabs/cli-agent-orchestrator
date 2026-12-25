"""The recorded Claude Code "Bypass Permissions mode" dialog, and a backend read for it.

The startup handler answers that dialog only when the launch asked for bypass mode and the
dialog is on the visible screen (#1781), so a test that wants it answered passes a command
that asks, and a backend that serves the dialog both from the history and from the viewport.
"""

from pathlib import Path
from typing import Callable

DIALOG = (Path(__file__).parent / "fixtures" / "claude_code_1781_bypass_dialog.txt").read_text()

# The command a default launch sends, and the one a profile with permissionMode: bypassPermissions sends.
ASKS_FOR_BYPASS = "unset X; claude --dangerously-skip-permissions"
ASKS_FOR_BYPASS_BY_MODE = "unset X; claude --permission-mode bypassPermissions"


def frames(*history: str) -> Callable[..., str]:
    """A ``get_history`` side effect.

    Each full-history read returns the next frame (the last one repeats). A viewport read
    (``visible_only=True``) returns the frame the last full read returned, so the screen
    and the history agree, as they do while a dialog is the newest thing drawn.
    """
    position = {"index": 0, "read": False}

    def read(_session: str, _window: str, **kwargs) -> str:
        if kwargs.get("visible_only"):
            return history[position["index"]]
        if position["read"]:
            position["index"] = min(position["index"] + 1, len(history) - 1)
        position["read"] = True
        return history[position["index"]]

    return read
