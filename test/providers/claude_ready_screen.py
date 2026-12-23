"""A fresh Claude Code launch's ready screen, for startup-handler tests.

A fresh launch is ready only once the EMPTY composer is drawn (the banner alone is not:
on a first run the folder-trust dialog follows it). ``READY_SCREEN`` is the recorded
2.1.288 startup capture: the banner, then the boxed ``❯ Try "..."`` placeholder prompt.
``BANNER_ONLY`` is the banner frame without the composer.
"""

from pathlib import Path

READY_SCREEN = (Path(__file__).parent / "fixtures" / "claude_code_865_startup_idle.txt").read_text()

BANNER_ONLY = (
    " ▐▛███▛█   Claude Code v2.1.288\n" "▝▜██████▀  Sonnet 5.5\n" " ▝▝   ▝▝   /home/user/project\n"
)
