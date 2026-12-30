"""The error envelope and the codes the API contract allows.

``message`` is written by this app, never copied from CAO, so it cannot carry terminal output or
message bodies.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

HTTP_STATUS: Dict[str, int] = {
    "cao_unreachable": 502,
    "cao_timeout": 504,
    "cao_auth_required": 502,
    "cao_incompatible": 502,
    "cao_error": 502,
    "not_found": 404,
    "not_waiting": 409,
    "prompt_changed": 409,
    "already_answered": 409,
    "conflict_changed": 409,
    "plan_expired": 409,
    "invalid_request": 400,
    "forbidden_host": 400,
    "too_many": 400,
    "internal": 500,
    # a host process that is not this profile's shelf owner (see RUNTIME_ELSEWHERE_MESSAGE)
    "runtime_elsewhere": 409,
    # a write went to CAO and CAO's answer did not come (see ASK_UNKNOWN_MESSAGE)
    "result_unknown": 502,
    # the host runs the call as another profile than the one it was asked for (see served.py)
    "wrong_profile": 409,
    # a host door's write that reached the backend after the page's time for it (see served.py)
    "request_expired": 409,
    # an answer to a prompt that only the terminal can answer (see ANSWER_IN_TERMINAL_MESSAGE)
    "answer_in_terminal": 409,
    # remote control
    "no_conductor": 409,
    "relay_exists": 409,
    "relay_cao_mismatch": 409,
    "risk_not_acknowledged": 400,
    "gateway_unavailable": 503,
    "gateway_refused": 502,
}

# ``runtime_elsewhere``: the host ran the call in a process that does not own this profile's data
# directory, so the call is refused before a runtime (a second config cache, ledger writer and
# poller on that directory) is built. Hermes: a secondary profile with the default
# ``plugins.isolation: in_process`` runs its plugin RPC in the gateway, but its REST routes, and so
# its shelf, in the profile's plugin host.
RUNTIME_ELSEWHERE_MESSAGE = (
    "On this Hermes profile the CAO Shelf runs in the profile's plugin host, which this page "
    "cannot call. Set plugins.isolation: host for this profile and restart the gateway, or focus "
    "an agent of the profile the gateway runs as (usually default)."
)
# (``runtime_elsewhere`` when the host cannot tell which process owns the directory is the Hermes
# host's own text: ``hermes/dashboard/plugin_rpc.py`` ``RUNTIME_UNKNOWN_MESSAGE``.)

# ``runtime_elsewhere`` when another process on this machine owns the data directory (it holds
# ``owner.lock``, see ``hermes/dashboard/runtimes.py`` ``own``; Hermes only): a standalone
# ``hermes dashboard`` or ``hermes serve`` beside the gateway. ``{owner}`` is the owner the lock
# file names (" (pid 4242, hermes gateway, since 2026-12-27 10:02 UTC)"), or empty.
OWNER_ELSEWHERE_MESSAGE = (
    "Another process on this machine runs this CAO Shelf{owner}, and only one may, so this one "
    "does not. Use that one (with Hermes: the gateway, as Hermes Desktop does), or stop it. This "
    "page tries again by itself."
)
# ``runtime_elsewhere`` when this process cannot take that lock for another reason than another
# owner (``{error}``: the OS error's name and text, ``ENOLCK: No locks available`` on a file system
# without locks): it does not run the CAO Shelf, as a second copy could then run beside it (fail
# closed). It tries again at each call.
OWNER_LOCK_FAILED_MESSAGE = (
    "This CAO Shelf cannot lock owner.lock in its data folder ({error}), so it does not run: "
    "without that lock a second copy could write the same data. Keep the folder on a disk that "
    "supports file locks. This page tries again by itself."
)

# ``result_unknown``: a write went out to CAO, and CAO's answer did not come (a read timeout, or
# the connection was lost after the request was sent). CAO may have done it, so a host must not
# offer the same write again as if nothing happened (not retryable). A failure that proves nothing
# was sent keeps its own code: a refused connection (``cao_unreachable``), a connect that timed
# out (``cao_timeout``), or an HTTP answer from CAO. A stop reports the outcome ``unknown``.
ASK_UNKNOWN_MESSAGE = (
    "CAO did not answer, so it is not known whether the message was sent. Check the conductor's "
    "chat before you ask again."
)
ANSWER_UNKNOWN_MESSAGE = (
    "CAO did not answer, so it is not known whether the answer was typed. Read the question again "
    "before you answer."
)
# A Start is not offered again with the same key: CAO's request key does not outlive a first
# session that was deleted since, so a retry could start the session (and its first message) twice.
START_UNKNOWN_MESSAGE = (
    "CAO did not answer, so it is not known whether the session started. Check the shelf before "
    "you start it again."
)

# ``answer_in_terminal`` (option ``screen_prompts``, so Hermes only): the terminal shows a Claude
# Code AskUserQuestion form that a typed answer answers wrongly: a multi-select question (a number
# and Enter ticks one option and submits the form) or a form of several questions (the number is
# taken as the text of the first answer). ``detail.form`` is ``multi_select`` or
# ``multi_question`` (``prompts.read_screen``). Nothing was typed, and the prompt is not counted as
# answered.
ANSWER_IN_TERMINAL_MESSAGE = (
    "This question has several choices or several questions, and an answer typed from here would "
    "be read wrongly, so nothing was typed. Answer it in the terminal."
)

# ``wrong_profile``: the host would run the call as another profile than the one the page asked for
# (or cannot tell which it runs it as), so nothing was done (``served.check_expected``).
WRONG_PROFILE_MESSAGE = (
    "This machine's gateway did not confirm that it runs this call as the Hermes profile the page "
    "asked for, so nothing was done. Focus an agent of that profile, or make this connection the "
    "window's own."
)

# ``request_expired``: a write of a host door with a deadline (Hermes plugin RPC) came with the
# time the page stops waiting for it (``expires_at``, in this backend's clock); it reached the
# backend too late, or its next CAO call could not end by then, so that call was not made. Nothing
# more of it is sent, so the page's "not known" ends with that time (``served.expiry_of``).
REQUEST_EXPIRED_MESSAGE = (
    "This request reached this machine too late (the page had stopped waiting for it), so nothing "
    "was sent to CAO. Try again."
)

RETRYABLE = frozenset({"cao_unreachable", "cao_timeout", "gateway_unavailable"})

# Failures that mean "CAO is not answering at all": a caller should stop sending more requests.
TRANSPORT_CODES = frozenset({"cao_unreachable", "cao_timeout", "cao_auth_required"})


class ShelfError(Exception):
    """An error that maps onto one HTTP status and one ``errors.schema.json`` envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Optional[Dict[str, Any]] = None,
        http_status: Optional[int] = None,
        retryable: Optional[bool] = None,
    ) -> None:
        super().__init__(message)
        if code not in HTTP_STATUS:
            raise ValueError(f"unknown error code {code!r}")
        self.code = code
        self.message = message[:300]
        self.detail = detail
        self.http_status = http_status if http_status is not None else HTTP_STATUS[code]
        # None: the code decides (``RETRYABLE``). Set for one error whose code is retryable but
        # where a blind retry is wrong, as for a Start that CAO may still be running.
        self._retryable = retryable
        # True when the request certainly never reached CAO: a refused connection, a connect that
        # timed out, or a refusal before the send (an ask whose checks ran out of time). Not part
        # of the envelope.
        self.not_sent = False

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE if self._retryable is None else self._retryable

    def inner(self) -> Dict[str, Any]:
        """The ``error`` object, also embedded in ``cao.error`` of the shelf."""
        out: Dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.detail:
            out["detail"] = self.detail
        return out

    def envelope(self) -> Dict[str, Any]:
        return {"error": self.inner()}
