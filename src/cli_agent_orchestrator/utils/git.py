"""The one never-raises ``git`` runner and the one scrubbed git environment.

Every caller that runs ``git`` and must not raise uses :func:`run_git`, with its hardening chosen
by parameters, and keeps a thin adapter that maps the outcome to what its own callers expect.

``run_git`` returns the ``subprocess.CompletedProcess`` for any exit code, a nonzero one included,
or a :class:`GitFailure` that names why git gave no exit code: ``timeout``, ``unavailable`` (the
launch failed, for example no ``git`` on ``PATH`` or a missing working directory), ``undecodable``
(the output did not decode) or ``invalid`` (an argument the OS cannot pass, such as a NUL byte).

The plain path calls ``subprocess.run`` and the new-session path calls ``subprocess.Popen``, both
through the ``subprocess`` module, so a test that patches either one still sees every call.
"""

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "GitFailure",
    "GitOutput",
    "SAFE_GIT_ENVIRONMENT",
    "run_git",
    "scrubbed_git_environment",
]

GitOutput = Literal["text", "bytes", "ascii"]
"""``text`` decodes with the locale (as ``text=True`` does), ``bytes`` keeps raw bytes and
``ascii`` decodes stdout strictly as ASCII, so any other byte there is the ``undecodable``
failure. In ``ascii`` form stderr is diagnostic only: other bytes become backslash escapes."""

SAFE_GIT_ENVIRONMENT: Mapping[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "LC_ALL": "C",
    "LANG": "C",
}


@dataclass(frozen=True)
class GitFailure:
    """Why git gave no exit code. ``error`` is the exception that said so."""

    kind: Literal["timeout", "unavailable", "undecodable", "invalid"]
    error: Exception


def scrubbed_git_environment(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """``os.environ`` without any ``GIT_*`` name, then the safe base, then ``extra``.

    Dropping every ``GIT_*`` name removes inherited redirects (``GIT_DIR``, ``GIT_WORK_TREE``,
    ``GIT_INDEX_FILE``, ``GIT_CONFIG*``, ``GIT_EXEC_PATH``, ``GIT_ALTERNATE_OBJECT_DIRECTORIES``,
    ...). A new dict on every call.
    """
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(SAFE_GIT_ENVIRONMENT)
    if extra:
        environment.update(extra)
    return environment


def run_git(
    args: Sequence[str],
    *,
    prefix: Sequence[str] = ("git",),
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float,
    new_session: bool = False,
    output: GitOutput = "text",
) -> subprocess.CompletedProcess[Any] | GitFailure:
    """Run ``[*prefix, *args]`` as an argv list with no shell. Never raises.

    ``prefix`` is the command and its global options (``-C <dir>``, ``-c key=value``, ...).
    ``cwd`` is the working directory, ``None`` for this process's own. ``env`` is passed to the
    child as given, the same object, and ``None`` inherits this process's environment.
    ``timeout`` bounds the run in seconds. ``new_session`` starts git in its own session and, on a
    timeout, kills that whole process group, so a child holding the output pipe cannot outlive the
    bound. ``output`` is the form of ``stdout`` and ``stderr`` (see :data:`GitOutput`). Stdin is
    never inherited, and both stdout and stderr are captured.
    """
    argv = [*prefix, *args]
    try:
        if new_session:
            completed = _run_in_session(argv, cwd, env, timeout, output == "text")
        else:
            completed = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=output == "text",
                timeout=timeout,
                env=env,
                stdin=subprocess.DEVNULL,
            )
        if output == "ascii":
            completed.stdout = completed.stdout.decode("ascii")
            completed.stderr = completed.stderr.decode("ascii", "backslashreplace")
    except subprocess.TimeoutExpired as error:
        return GitFailure("timeout", error)
    except UnicodeDecodeError as error:
        return GitFailure("undecodable", error)
    except OSError as error:
        return GitFailure("unavailable", error)
    except ValueError as error:
        return GitFailure("invalid", error)
    return completed


def _run_in_session(
    argv: list[str], cwd: str | None, env: Mapping[str, str] | None, timeout: float, text: bool
) -> subprocess.CompletedProcess[Any]:
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
