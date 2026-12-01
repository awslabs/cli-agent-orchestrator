"""Identity resolution — the env-to-HTTP seam (A2, BR-1).

Deferred to call-time (not read at import) so ``import cao_workflow`` stays
side-effect-free — importing must not raise for code paths that never call
``run_step`` (e.g. a static lint pass that only parses the script).
"""

from __future__ import annotations

import os

from cao_workflow.exceptions import ShimIdentityError

_RUN_ID_VAR = "CAO_WORKFLOW_RUN_ID"
_GENERATION_VAR = "CAO_WORKFLOW_GENERATION"
_BASE_URL_VAR = "CAO_API_BASE_URL"
# The server's name for this variable is ``RUN_TOKEN_ENV_VAR`` in
# ``cli_agent_orchestrator/security/run_tokens.py``. The shim cannot import it
# (BR-2), so the name is repeated here and a test pins the two together.
_RUN_TOKEN_VAR = "CAO_WORKFLOW_RUN_TOKEN"


def _read_identity_env(surface: str) -> "tuple[str, str, str]":
    """Resolve (run_id, generation, base_url) from os.environ.

    Raises ``ShimIdentityError`` naming only the missing var(s) — never
    echoes a value that WAS present.

    ``surface`` is the public function the author actually called (``"step"``
    or ``"run_step"``) and is interpolated into the message so this shared
    helper never names a function the author did not call (BR-7). It is the
    ONLY thing it adds to that message: the ``missing`` list is computed
    exactly as before and no present value enters the text (SR-2).
    """
    run_id = os.environ.get(_RUN_ID_VAR)
    generation = os.environ.get(_GENERATION_VAR)
    base_url = os.environ.get(_BASE_URL_VAR)

    missing = [
        name
        for name, value in (
            (_RUN_ID_VAR, run_id),
            (_GENERATION_VAR, generation),
            (_BASE_URL_VAR, base_url),
        )
        if value is None
    ]
    if missing:
        raise ShimIdentityError(
            f"missing {', '.join(missing)} — {surface}() must be called from a "
            "script spawned by `cao workflow run` (see the authoring guide's "
            "contract section)"
        )
    assert run_id is not None and generation is not None and base_url is not None
    return run_id, generation, base_url


def _read_run_token() -> "str | None":
    """Return the run token the server gave this script, or ``None``.

    The server sets ``CAO_WORKFLOW_RUN_TOKEN`` only when API authentication is
    on, so an absent or empty value is the normal case and never an error: the
    request then carries no ``Authorization`` header, as before. Read at call
    time, like the identity variables. The value is a credential: it goes into
    that one header and into no message, log line or exception.
    """
    return os.environ.get(_RUN_TOKEN_VAR) or None
