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
# ``runtime_elsewhere`` when the host cannot tell which process owns the directory (a host version
# that renamed what the plugin reads): refused, never served, so no second owner can start.
RUNTIME_UNKNOWN_MESSAGE = (
    "This Hermes version does not tell the CAO Shelf which process runs this profile's shelf, so "
    "this page does not call it here. Update the CAO Shelf plugin to one made for this Hermes."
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
    ) -> None:
        super().__init__(message)
        if code not in HTTP_STATUS:
            raise ValueError(f"unknown error code {code!r}")
        self.code = code
        self.message = message[:300]
        self.detail = detail
        self.http_status = http_status if http_status is not None else HTTP_STATUS[code]
        # True only when the request certainly never reached CAO (the connection was refused).
        # Not part of the envelope.
        self.not_sent = False

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE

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
