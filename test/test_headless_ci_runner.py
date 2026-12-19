"""Exercise the headless shell runner with a fake, local cao command."""

import json
import os
import subprocess
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1] / "examples/basics/headless-ci/run.sh"
EXIT_WITHOUT_JSON = "__EXIT__"


def _status_payload(conductor_status: str, worker_statuses: tuple[str, ...]) -> str:
    """The real `cao session status --workers --json` shape: conductor first."""
    return json.dumps(
        {
            "session": "cao-ci-test",
            "conductor": {
                "id": "conductor",
                "agent_profile": "ci_developer",
                "provider": "mock_cli",
                "status": conductor_status,
                "last_output": "",
            },
            "workers": [
                {
                    "id": f"worker-{index}",
                    "agent_profile": "developer",
                    "provider": "mock_cli",
                    "status": status,
                }
                for index, status in enumerate(worker_statuses)
            ],
        },
        indent=2,
    )


def _write_fake_cao(tmp_path: Path, calls: Path) -> None:
    """Fake `cao`: `session status --json` serves poll_<n>, else poll_default."""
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
        f'      payload=$(cat "{tmp_path}/poll_$count" 2>/dev/null || cat "{tmp_path}/poll_default")\n'
        f'      if [ "$payload" = "{EXIT_WITHOUT_JSON}" ]; then exit 1; fi\n'
        "      printf '%s\\n' \"$payload\" ;;\n"
        "    esac ;;\n"
        "esac\n"
    )
    fake_cao.chmod(0o755)


def _run_runner(
    tmp_path: Path, *, timeout: int, caller_locale: str | None = None
) -> subprocess.CompletedProcess:
    fake_tr = tmp_path / "tr"
    fake_tr.write_text("#!/bin/sh\nexit 1\n")
    fake_tr.chmod(0o755)
    return subprocess.run(
        [str(RUNNER), "mock request"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            **({"LC_ALL": caller_locale} if caller_locale else {}),
            "CAO_CI_TIMEOUT": str(timeout),
            "CAO_CI_POLL_INTERVAL": "0",
        },
        capture_output=True,
        text=True,
        timeout=8,
    )


@pytest.mark.parametrize(
    ("polls", "expected_code", "caller_locale", "expected_polls", "expected_stderr"),
    [
        ([("idle", ())], 0, None, 1, "agent reached idle"),
        ([("error", ())], 1, None, 1, "agent reached error"),
        ([("waiting_user_answer", ())], 1, None, 1, "agent is waiting for input"),
        ([("", ()), ("completed", ())], 0, None, 2, "agent reached completed"),
        ([("processing", ()), ("completed", ())], 0, None, 2, "agent reached completed"),
        ([("idle", ("error",))], 1, None, 1, "delegated worker reached error"),
        (
            [("idle", ("processing",)), ("idle", ("completed",))],
            0,
            None,
            2,
            "agent reached idle",
        ),
        (
            [("completed", ("processing",)), ("completed", ("error",))],
            1,
            None,
            2,
            "delegated worker reached error",
        ),
        (
            [("idle", ("waiting_user_answer",))],
            1,
            None,
            1,
            "delegated worker reached waiting_user_answer",
        ),
        ([("idle", ())], 0, "tr_TR.ISO8859-9", 1, "agent reached idle"),
    ],
)
def test_headless_runner_handles_conductor_and_worker_states(
    tmp_path: Path,
    polls: list[tuple[str, tuple[str, ...]]],
    expected_code: int,
    caller_locale: str | None,
    expected_polls: int,
    expected_stderr: str,
):
    calls = tmp_path / "calls"
    _write_fake_cao(tmp_path, calls)
    for index, (conductor_status, worker_statuses) in enumerate(polls, 1):
        payload = (
            EXIT_WITHOUT_JSON
            if not conductor_status
            else _status_payload(conductor_status, worker_statuses)
        )
        (tmp_path / f"poll_{index}").write_text(payload)
    (tmp_path / "poll_default").write_text(_status_payload("completed", ()))
    result = _run_runner(tmp_path, timeout=3, caller_locale=caller_locale)
    assert result.returncode == expected_code, result.stderr
    assert expected_stderr in result.stderr
    assert calls.read_text().strip() == str(expected_polls)


@pytest.mark.parametrize(
    ("polls", "default_payload", "expected_code", "expected_polls", "expected_stderr"),
    [
        # Every poll fails (dead server, auth refusal, deleted session): give up
        # after three consecutive failures, long before CAO_CI_TIMEOUT.
        (
            [EXIT_WITHOUT_JSON] * 3,
            EXIT_WITHOUT_JSON,
            1,
            3,
            "cao session status failed 3 consecutive polls",
        ),
        # One failed poll is still tolerated.
        (
            [EXIT_WITHOUT_JSON, _status_payload("completed", ())],
            None,
            0,
            2,
            "agent reached completed",
        ),
        # Successful polls reset the count, so failures separated by a success
        # never reach the limit.
        (
            [
                EXIT_WITHOUT_JSON,
                _status_payload("processing", ()),
                EXIT_WITHOUT_JSON,
                _status_payload("processing", ()),
                EXIT_WITHOUT_JSON,
                _status_payload("completed", ()),
            ],
            None,
            0,
            6,
            "agent reached completed",
        ),
    ],
)
def test_headless_runner_counts_consecutive_failed_polls(
    tmp_path: Path,
    polls: list[str],
    default_payload: str | None,
    expected_code: int,
    expected_polls: int,
    expected_stderr: str,
):
    calls = tmp_path / "calls"
    _write_fake_cao(tmp_path, calls)
    for index, payload in enumerate(polls, 1):
        (tmp_path / f"poll_{index}").write_text(payload)
    (tmp_path / "poll_default").write_text(
        default_payload if default_payload is not None else _status_payload("completed", ())
    )
    result = _run_runner(tmp_path, timeout=600)
    assert result.returncode == expected_code, result.stderr
    assert expected_stderr in result.stderr
    assert calls.read_text().strip() == str(expected_polls)
