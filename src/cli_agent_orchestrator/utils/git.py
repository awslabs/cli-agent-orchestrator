"""The one never-raises ``git`` runner and the one scrubbed git environment.

Every caller that runs ``git`` and must not raise uses :func:`run_git`, with its hardening chosen
by parameters, and keeps a thin adapter that maps the outcome to what its own callers expect.

``run_git`` returns the ``subprocess.CompletedProcess`` for any exit code, a nonzero one included,
or a :class:`GitFailure` that names why git gave no exit code: ``timeout``, ``unavailable`` (the
launch failed, for example no ``git`` on ``PATH`` or a missing working directory), ``undecodable``
(the output did not decode), ``too_large`` (more output than ``max_output``) or ``invalid`` (an
argument the OS cannot pass, such as a NUL byte, or parameters that don't go together).

The plain path calls ``subprocess.run`` and the new-session path calls ``subprocess.Popen``, both
through the ``subprocess`` module, so a test that patches either one still sees every call.
"""

import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import IO, Any, Literal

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


_CLEANUP_SECONDS = 5.0


@dataclass(frozen=True)
class GitFailure:
    """Why git gave no exit code. ``error`` is the exception that said so."""

    kind: Literal["timeout", "unavailable", "undecodable", "too_large", "invalid"]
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
    stdin: bytes | None = None,
    max_output: int | None = None,
) -> subprocess.CompletedProcess[Any] | GitFailure:
    """Run ``[*prefix, *args]`` as an argv list with no shell. Never raises.

    ``prefix`` is the command and its global options (``-C <dir>``, ``-c key=value``, ...).
    ``cwd`` is the working directory, ``None`` for this process's own. ``env`` is passed to the
    child as given, the same object, and ``None`` inherits this process's environment.
    ``timeout`` bounds the run in seconds. ``new_session`` starts git in its own session and, on a
    timeout, kills that whole process group, so a child holding the output pipe cannot outlive the
    bound. ``output`` is the form of ``stdout`` and ``stderr`` (see :data:`GitOutput`). Stdin is
    never inherited: it is empty, or the ``stdin`` bytes, which need a ``bytes`` or ``ascii``
    ``output``. Both stdout and stderr are captured. ``max_output`` stops git soon after it wrote
    more than that many bytes to stdout, and never reads them into memory. It needs
    ``new_session`` and a ``bytes`` or ``ascii`` ``output``.
    """
    argv = [*prefix, *args]
    capped = max_output is not None
    if (output == "text" and (stdin is not None or capped)) or (capped and not new_session):
        return GitFailure("invalid", ValueError("these run_git parameters don't go together"))
    # ``subprocess.run`` takes ``input`` or ``stdin``, never both.
    feed: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        if new_session:
            completed = _run_in_session(
                argv, cwd, env, timeout, output == "text", stdin, max_output
            )
        else:
            completed = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=output == "text",
                timeout=timeout,
                env=env,
                **feed,
            )
        if output == "ascii":
            completed.stdout = completed.stdout.decode("ascii")
            completed.stderr = completed.stderr.decode("ascii", "backslashreplace")
    except subprocess.TimeoutExpired as error:
        return GitFailure("timeout", error)
    except _OutputTooLarge as error:
        return GitFailure("too_large", error)
    except UnicodeDecodeError as error:
        return GitFailure("undecodable", error)
    except OSError as error:
        return GitFailure("unavailable", error)
    except ValueError as error:
        return GitFailure("invalid", error)
    return completed


class _OutputTooLarge(Exception):
    """git wrote more than the caller allows."""


def _run_in_session(
    argv: list[str],
    cwd: str | None,
    env: Mapping[str, str] | None,
    timeout: float,
    text: bool,
    stdin: bytes | None,
    max_output: int | None,
) -> subprocess.CompletedProcess[Any]:
    # A capped run writes to a file, whose size can be watched while git runs. Its stdin comes
    # from a file too: on Python 3.11 and 3.12, communicate() never sends the rest of its input
    # once a timeout has interrupted it (python/cpython#141473).
    capture = None if max_output is None else tempfile.TemporaryFile()
    feed = None
    try:
        if capture is not None and stdin is not None:
            feed = tempfile.TemporaryFile()
            feed.write(stdin)
            feed.seek(0)
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=feed or (subprocess.DEVNULL if stdin is None else subprocess.PIPE),
            stdout=capture or subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=text,
            env=env,
            start_new_session=True,
        )
        try:
            if capture is None or max_output is None:
                stdout, stderr = process.communicate(stdin, timeout=timeout)
            else:
                stderr = _wait_capped(process, capture, timeout, max_output)
                capture.seek(0)
                stdout = capture.read()
        except BaseException:  # Also Ctrl-C, which a program in its own session doesn't get.
            if process.returncode is None:  # Once it was waited for, its number can be another's.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    process.kill()
            with suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=_CLEANUP_SECONDS)
            raise
    finally:
        for file in (capture, feed):
            if file is not None:
                file.close()
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _wait_capped(
    process: subprocess.Popen[Any],
    capture: IO[bytes],
    timeout: float,
    max_output: int,
) -> Any:
    """Wait for git and return its stderr, looking at the size of ``capture`` ten times a second."""
    deadline = time.monotonic() + timeout
    done = False
    while not done:
        try:
            left = max(0.0, deadline - time.monotonic())
            _, stderr = process.communicate(timeout=min(0.1, left))
            done = True
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise
        if os.fstat(capture.fileno()).st_size > max_output:
            raise _OutputTooLarge(f"more than {max_output} bytes")
    return stderr
