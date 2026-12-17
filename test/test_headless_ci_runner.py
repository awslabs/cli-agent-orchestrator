"""Exercise the headless shell runner with a fake, local cao command."""

import os
import subprocess
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1] / "examples/basics/headless-ci/run.sh"


@pytest.mark.parametrize(
    ("statuses", "expected_code", "caller_locale"),
    [
        (["idle"], 0, None),
        (["error"], 1, None),
        (["waiting_user_answer"], 1, None),
        (["", "completed"], 0, None),
        (["processing", "completed"], 0, None),
        (["idle"], 0, "tr_TR.ISO8859-9"),
    ],
)
def test_headless_runner_handles_locale_and_transient_status_failures(
    tmp_path: Path, statuses: list[str], expected_code: int, caller_locale: str | None
):
    calls = tmp_path / "calls"
    fake_cao = tmp_path / "cao"
    fake_cao.write_text(
        "#!/bin/sh\n"
        '[ "$LC_ALL" = C ] || exit 17\n'
        'case "$1 $2" in\n'
        '  "session status")\n'
        '    case " $* " in *" --json "*)\n'
        f'      count=$(cat "{calls}" 2>/dev/null || echo 0)\n'
        "      count=$((count + 1))\n"
        f'      echo "$count" > "{calls}"\n'
        '      case "$count" in\n'
        + "".join(
            f"        {index}) "
            + (
                f'echo \'{{"conductor":{{"status":"{status}"}},'
                '"workers":[{"status":"error"}]}\' ;;\n'
                if status
                else "exit 1 ;;\n"
            )
            for index, status in enumerate(statuses, 1)
        )
        + '        *) echo \'{"conductor":{"status":"completed"},"workers":[]}\' ;;\n'
        "      esac ;;\n"
        "    esac ;;\n"
        "esac\n"
    )
    fake_cao.chmod(0o755)
    fake_tr = tmp_path / "tr"
    fake_tr.write_text("#!/bin/sh\nexit 1\n")
    fake_tr.chmod(0o755)
    result = subprocess.run(
        [str(RUNNER), "mock request"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            **({"LC_ALL": caller_locale} if caller_locale else {}),
            "CAO_CI_TIMEOUT": "3",
            "CAO_CI_POLL_INTERVAL": "0",
        },
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == expected_code, result.stderr
    if statuses[0] == "error":
        assert "agent reached error" in result.stderr
    elif statuses[0] == "waiting_user_answer":
        assert "agent is waiting for input" in result.stderr
    if not statuses[0] or statuses[0] == "processing":
        assert calls.read_text().strip() == "2"
