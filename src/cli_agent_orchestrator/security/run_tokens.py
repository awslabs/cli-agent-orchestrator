"""Run tokens: the credential of one script-tier workflow run (issue #829).

A workflow script runs as a child process of the API server and calls back to
``POST /terminals/run-step`` to launch each agent step. With API authentication
on, that call needs a bearer. The script must not hold the operator's token: it
usually carries admin scope, and plan approval is admin-only so that an agent
cannot approve the plan it wrote.

A run token is what the script holds instead:

* the server mints it when it spawns the script, and only when authentication
  is on;
* it is bound to one ``(run_id, generation)`` pair;
* only the run-step route accepts it, with write scope, and only for a request
  that names the same pair (``security/auth.py::get_run_step_caller`` and the
  route handler enforce this);
* it is revoked as soon as the script exits, or reaches its time limit (before
  the script is signalled, so one that traps the signal has no usable token
  while it is reaped), or the run is cancelled; the ``finally`` of the drive
  is only the backstop. It is replaced when the run is resumed, so a run has
  one live token at most.

The store is in memory and is never persisted, like the live
``ScriptRunRecord``. After a server restart no run token is valid; the run is an
orphan at that point and ``cao workflow resume`` re-drives it with a new token.

Only a SHA-256 digest of each token is kept. A lookup is one dictionary read
keyed by that digest, so its timing does not depend on how much of a guessed
token is right.

This module imports nothing from the rest of CAO.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
from dataclasses import dataclass
from typing import Dict, Optional

#: Environment variable that carries the token to the script process. The
#: workflow SDK keeps its own copy of this name (it cannot import CAO);
#: ``test/cao_workflow/test_run_token.py`` pins the two together.
RUN_TOKEN_ENV_VAR = "CAO_WORKFLOW_RUN_TOKEN"

#: Marks a bearer as a run token, so that a refused one gets a message about
#: the run and not about the operator's token or an identity provider.
RUN_TOKEN_PREFIX = "cao-run-"

_TOKEN_BYTES = 32


@dataclass(frozen=True)
class RunTokenGrant:
    """The run and generation that a run token is bound to."""

    run_id: str
    generation: str


_lock = threading.Lock()
_grant_by_digest: Dict[str, RunTokenGrant] = {}
_digest_by_run: Dict[str, str] = {}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mint(run_id: str, generation: str) -> str:
    """Return a new token bound to ``(run_id, generation)``.

    An earlier token of the same run stops working: a resumed run is a new
    generation, and its earlier process must not keep a usable credential.
    """
    token = RUN_TOKEN_PREFIX + secrets.token_urlsafe(_TOKEN_BYTES)
    digest = _digest(token)
    with _lock:
        previous = _digest_by_run.pop(run_id, None)
        if previous is not None:
            _grant_by_digest.pop(previous, None)
        _grant_by_digest[digest] = RunTokenGrant(run_id=run_id, generation=generation)
        _digest_by_run[run_id] = digest
    return token


def resolve(token: str) -> Optional[RunTokenGrant]:
    """Return the grant of a live run token, or ``None`` for any other string."""
    if not token.startswith(RUN_TOKEN_PREFIX):
        return None
    with _lock:
        return _grant_by_digest.get(_digest(token))


def revoke(token: str) -> None:
    """Make ``token`` stop working. A token that is not live is left alone.

    The runner revokes the token it minted, not "the token of the run": when a
    resume has already replaced it, the newer token stays valid.
    """
    digest = _digest(token)
    with _lock:
        grant = _grant_by_digest.pop(digest, None)
        if grant is not None and _digest_by_run.get(grant.run_id) == digest:
            del _digest_by_run[grant.run_id]


def revoke_run(run_id: str) -> None:
    """Make the live token of ``run_id`` stop working, if it has one."""
    with _lock:
        digest = _digest_by_run.pop(run_id, None)
        if digest is not None:
            _grant_by_digest.pop(digest, None)


def has_run_token_shape(token: str) -> bool:
    """Return whether ``token`` is written like a run token, live or not."""
    return token.startswith(RUN_TOKEN_PREFIX)


__all__ = [
    "RUN_TOKEN_ENV_VAR",
    "RUN_TOKEN_PREFIX",
    "RunTokenGrant",
    "has_run_token_shape",
    "mint",
    "resolve",
    "revoke",
    "revoke_run",
]
