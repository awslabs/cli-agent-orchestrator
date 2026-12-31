"""HTTP transport — the shim's one call site (A5, and the original WorkflowShim
design's BR-8/BR-9, which are urllib-transport rules — NOT issue #583's
``shim-step-surface`` BR-8/BR-9 of the same numbers, which govern the recovery
key and the shared step core).

stdlib ``urllib`` only, no third-party HTTP client, no connection pooling, no
retry. The socket timeout carries a fixed slack over the caller's/base
timeout. Opt-in user waits add their cumulative cap to that budget, or use
an unlimited socket timeout when the caller leaves user waiting uncapped.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Shim-local tuning constant — lives here, not in the server's constants.py,
# because the shim must not import from cli_agent_orchestrator.* (BR-2).
_TRANSPORT_SLACK = 30.0

_BASE_TIMEOUT_DEFAULT = 600.0


class _NoRedirect(HTTPRedirectHandler):
    """Refuse every redirect.

    ``urllib``'s default handler follows a 301/302/303 answer to a POST as a
    GET and sends the same headers to the new location, ``Authorization``
    included, even when that is another host or port. The run token must only
    go to ``CAO_API_BASE_URL``, and CAO's run-step route never redirects, so a
    3xx is not followed: it comes back as an ``HTTPError`` and is reported as
    the HTTP status it is.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# The one opener the shim uses. Kept under the name ``urlopen`` and called as
# ``urlopen(request, timeout=...)`` so there is a single seam for tests.
urlopen = build_opener(_NoRedirect).open


@dataclass(frozen=True)
class _Response:
    status: int
    body: str


def _post(
    url: str, body: dict, timeout: "float | None" = None, bearer: "str | None" = None
) -> _Response:
    """POST ``body`` as JSON to ``url``. One fresh socket, no retry.

    ``bearer`` is the script's run token when the server issued one (API
    authentication on); it is sent as ``Authorization: Bearer <token>``. With
    no token the request carries no ``Authorization`` header at all.

    A redirect is never followed (see ``_NoRedirect``): a 3xx answer is
    returned as that status, so the bearer is not sent anywhere else.

    Raises ``URLError`` (including ``socket.timeout``, a URLError subclass)
    unchanged on transport failure — the caller (``run_step``) wraps it into
    ``ShimTransportError``.
    """
    base_timeout = timeout if timeout is not None else _BASE_TIMEOUT_DEFAULT
    socket_timeout: float | None = base_timeout + _TRANSPORT_SLACK
    if body.get("timeout_excludes_waiting"):
        max_waiting = body.get("max_waiting")
        socket_timeout = None if max_waiting is None else socket_timeout + max_waiting
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    request = Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(
            request, timeout=socket_timeout
        ) as response:  # noqa: S310 — fixed internal URL
            response_body = response.read().decode("utf-8")
            return _Response(status=response.getcode(), body=response_body)
    except HTTPError as e:
        # A non-2xx status — urllib raises this rather than returning it, but
        # it is a server response (not a transport failure), so it surfaces
        # as a normal _Response for run_step to turn into ShimHTTPError, not
        # ShimTransportError.
        return _Response(status=e.code, body=e.read().decode("utf-8"))


__all__ = ["_post", "_Response", "_TRANSPORT_SLACK", "URLError"]
