"""A read-only client for CAO's REST API on loopback.

* ``http`` on 127.0.0.1, ``localhost`` or ``::1`` only (``validate_cao_url``). A host that turns on
  ``loopback_numbers`` (``options.HostOptions``; Hermes) resolves ``localhost`` once, when it is
  first checked, and each call connects to the loopback number it resolved to
  (``loopback_addresses``): no call with a deadline waits on a resolver. The request still names
  the configured host (``Host: localhost:<port>``). Without it (Kiro Crew) each check resolves it,
  and the connect resolves the name.
* Redirects are refused, environment proxies are ignored, responses are capped at 4 MiB.
* Connect timeout 2 s, read timeout 10 s (a caller may pass a longer read timeout). A read can be
  given a time (``within``) that it ends by, across the connect, the headers and the whole body.
* Every id and name is validated before it is placed in a URL.
* CAO failures are mapped to the error codes of api-contract.md.

This class only ever sends ``GET``. The write calls (inbox message, input, start, stop) live in
``actions.py``, behind the steering endpoints, in a subclass that widens ``ALLOWED_METHODS``.
"""

from __future__ import annotations

import functools
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple

from .errors import REQUEST_EXPIRED_MESSAGE, ShelfError

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 10.0
MAX_SESSIONS = 500
MAX_TERMINALS = 200
MAX_PROFILES = 500
SESSION_PREFIX = "cao-"

_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
_CAO_NAME_RE = re.compile(r"cao-[A-Za-z0-9][A-Za-z0-9_-]{0,58}")
_TERMINAL_ID_RE = re.compile(r"[a-f0-9]{8}")
_OUTPUT_MODES = ("full", "last", "screen")
# The headers a failed CAO ``POST /sessions`` says its start failure in (CAO releases after
# 2.8.0, CAO's ``utils/start_failure.py``). CAO's body (its ``detail`` text) is never read.
START_REASON_HEADER = "X-CAO-Start-Reason"
START_PROVIDER_HEADER = "X-CAO-Start-Provider"
START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER = "X-CAO-Start-Init-Timeout-Follows-Setting"
START_INIT_TIMEOUT_SECONDS_HEADER = "X-CAO-Start-Init-Timeout-Seconds"
START_INIT_TIMEOUT_SETTING_HEADER = "X-CAO-Start-Init-Timeout-Setting"


MAX_INIT_TIMEOUT = 86400  # a provider_init_timeout above a day is not believed


def init_timeout_value(raw: Any) -> Optional[int]:
    """A ``provider_init_timeout`` CAO reported: a whole number of seconds, 1 to a day."""
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= MAX_INIT_TIMEOUT:
        return None
    return raw


MAX_START_ALLOWANCE = 5 * MAX_INIT_TIMEOUT  # CAO's allowance is at most 4T + 60 s


def start_allowance_value(raw: Any) -> Optional[int]:
    """A ``start_allowance_seconds`` CAO reported: a whole number of seconds, 1 to five days."""
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= MAX_START_ALLOWANCE:
        return None
    return raw


_START_FAILURE_WORD = re.compile(r"[a-z][a-z_]{0,39}")


def extract_cao_start_failure(headers: Any) -> Dict[str, Any]:
    """The start failure a CAO error response declares in its ``X-CAO-Start-*`` headers
    (``POST /sessions``; CAO releases after 2.8.0).

    ``headers`` is the response's headers (anything with a case-insensitive ``get``, as
    ``HTTPError.headers`` is). Returns ``reason`` (a lower-case code), with ``provider`` (a
    provider name), ``init_timeout_follows_setting`` (a bool), ``init_timeout_seconds`` (the
    ``provider_init_timeout`` the failed wait read, 1 s to a day) and ``init_timeout_setting``
    (``server`` or ``profile``: where that value came from) when CAO said them, and an empty dict
    for a response that says no reason (an older CAO, or not CAO). The body is never read: CAO's
    text is not this app's to show.
    """
    get = getattr(headers, "get", None)
    if not callable(get):
        return {}
    reason = get(START_REASON_HEADER)
    if not isinstance(reason, str) or not _START_FAILURE_WORD.fullmatch(reason):
        return {}
    failure: Dict[str, Any] = {"reason": reason}
    provider = get(START_PROVIDER_HEADER)
    if isinstance(provider, str) and _START_FAILURE_WORD.fullmatch(provider):
        failure["provider"] = provider
    follows = get(START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER)
    if follows in ("true", "false"):
        failure["init_timeout_follows_setting"] = follows == "true"
    seconds = get(START_INIT_TIMEOUT_SECONDS_HEADER)
    if isinstance(seconds, str) and re.fullmatch(r"[1-9][0-9]{0,5}", seconds):
        value = init_timeout_value(int(seconds))
        if value is not None:
            failure["init_timeout_seconds"] = value
    setting = get(START_INIT_TIMEOUT_SETTING_HEADER)
    if setting in ("server", "profile"):
        failure["init_timeout_setting"] = setting
    return failure


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


# A host name's loopback numbers, resolved once in this process (Copilot 5065031606). A name that
# does not resolve, or not only to loopback, is not kept: it is refused each time it is asked.
_RESOLVED: Dict[str, Tuple[str, ...]] = {}
_RESOLVED_LOCK = threading.Lock()


def loopback_addresses(host: str) -> Tuple[str, ...]:
    """The loopback numbers to connect to for ``host``: a loopback number itself, else the
    numbers the name resolved to the first time it was asked, all of them loopback. Raises
    ``OSError`` when it does not resolve, or not only to loopback (nothing is connected)."""
    bare = host.strip("[]")
    if _is_loopback(bare):
        return (bare,)
    key = bare.lower()
    with _RESOLVED_LOCK:
        known = _RESOLVED.get(key)
    if known is not None:
        return known
    found: List[str] = []
    for info in socket.getaddrinfo(key, 80, type=socket.SOCK_STREAM):
        address = str(info[4][0])
        if address not in found:
            found.append(address)
    if not found or not all(_is_loopback(a) for a in found):
        raise ConnectionRefusedError(f"{key} does not resolve to loopback only")
    with _RESOLVED_LOCK:
        return _RESOLVED.setdefault(key, tuple(found))


def reset_resolver_after_fork() -> None:
    """In a child made by ``fork``: a new resolver lock, as a thread that held it is not in the
    child and would never release it (Copilot 5065564058). The numbers resolved so far are kept:
    each is published whole. Called by the Hermes host's fork hook
    (``hermes/dashboard/runtimes.py``), the one host that turns on ``loopback_numbers``."""
    global _RESOLVED_LOCK
    _RESOLVED_LOCK = threading.Lock()


def validate_cao_url(url: Any, *, once: bool = False) -> str:
    """Return the normalised base URL, or raise ``forbidden_host``.

    Only ``http`` with a loopback host, no credentials, no path, query or fragment. ``localhost``
    is resolved and every address it resolves to must be loopback. With ``once`` (the
    ``loopback_numbers`` option), it is resolved once per process (``loopback_addresses``).
    """

    def refuse(why: str) -> ShelfError:
        return ShelfError("forbidden_host", f"cao_url is not allowed: {why}")

    if not isinstance(url, str) or not url or len(url) > 200:
        raise refuse("empty or too long")
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise refuse("not a valid URL") from None
    if parts.scheme != "http":
        raise refuse("only http is allowed")
    if parts.username or parts.password:
        raise refuse("no credentials")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise refuse("no path, query or fragment")
    host = (parts.hostname or "").lower()
    if host not in _LOOPBACK_NAMES:
        raise refuse("host must be 127.0.0.1, localhost or ::1")
    if host == "localhost" and once:
        try:
            loopback_addresses(host)
        except ConnectionRefusedError:
            raise refuse("localhost does not resolve to loopback") from None
        except OSError:
            raise refuse("localhost does not resolve") from None
    elif host == "localhost":
        try:
            found = {
                info[4][0] for info in socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
            }
        except OSError:
            raise refuse("localhost does not resolve") from None
        if not found or not all(_is_loopback(str(a)) for a in found):
            raise refuse("localhost does not resolve to loopback")
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}" if port else f"http://{shown}"


class _ConnectTimeout(TimeoutError):
    """Connecting to CAO timed out: the request was not sent."""


class _SendExpired(OSError):
    """The connect ended after the write's expiry: the request was not sent."""


class RequestExpired(ShelfError):
    """A CAO call of a write that could not end, or start, by the write's expiry: not made."""

    def __init__(self) -> None:
        super().__init__("request_expired", REQUEST_EXPIRED_MESSAGE)
        self.not_sent = True


class _EndingSocket(socket.socket):
    """A connected socket whose each receive waits at most until ``end`` (on ``clock``), so
    the whole answer, headers and body, ends by then however CAO trickles it."""

    end = 0.0
    wait = READ_TIMEOUT
    clock: Callable[[], float] = staticmethod(time.monotonic)

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        left = self.end - self.clock()
        if left <= 0:
            raise TimeoutError("the read's time ran out")
        self.settimeout(min(self.wait, left))
        return super().recv_into(buffer, nbytes, flags)


class ConnectTimeout(ConnectionError):
    """The connection to CAO was not made within ``CONNECT_TIMEOUT``: nothing was sent.

    Not a ``TimeoutError``, which means the request went out and CAO did not answer in time.
    (``_NumberedConnection``, the ``loopback_numbers`` one, says ``_ConnectTimeout`` instead.)"""


class _LoopbackConnection(http.client.HTTPConnection):
    """Connects with a short connect timeout, then reads with the request's timeout, and refuses a
    peer that is not on loopback even if a name resolved elsewhere."""

    def connect(self) -> None:
        read_timeout = self.timeout
        try:
            sock = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT)
        except TimeoutError:
            raise ConnectTimeout("CAO did not accept the connection in time") from None
        if not _is_loopback(str(sock.getpeername()[0])):
            sock.close()
            raise ConnectionRefusedError("peer is not on loopback")
        sock.settimeout(read_timeout if isinstance(read_timeout, (int, float)) else READ_TIMEOUT)
        self.sock = sock


class _NumberedConnection(_LoopbackConnection):
    """The ``loopback_numbers`` connection (Hermes). It connects to the host's loopback numbers,
    resolved once (``loopback_addresses``), in order, so the connect resolves no name; the request
    keeps the host's name in ``Host``. A connect that times out says so (``_ConnectTimeout``: not
    sent). With ``end`` (on ``clock``), the connect and every receive end by then too. With
    ``expiry`` (a write's, on ``clock``), it is checked after the connect and before each send (the
    headers, then each part of the body): past it before any byte went out, nothing is sent
    (``_SendExpired``; also when the connect took it past); past it after part of the request went
    out, the rest is not sent and CAO may have that part, so it is no answer (a timeout after the
    send). Each send waits at most the time left to the expiry (Copilot 5065564091); one that runs
    out of time may have sent part of the request, so it is no answer too. An ``expiry`` without an
    ``end`` (a cutoff for the send only, ``CaoClient.send_by``) leaves the answer the request's
    wait."""

    def __init__(
        self,
        *args: Any,
        end: Optional[float] = None,
        expiry: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._end, self._expiry, self._clock = end, expiry, clock
        self._sent_any = False
        self._wait = READ_TIMEOUT

    def send(self, data: Any) -> None:
        if self.sock is None and self.auto_open:
            self.connect()  # as ``HTTPConnection.send`` does, so the check below comes after it
        left = None if self._expiry is None else self._expiry - self._clock()
        if left is not None and left <= 0:
            if self.sock is not None:
                self.sock.close()
                self.sock = None
            if not self._sent_any:
                raise _SendExpired("the write's time ran out before it was sent")
            raise TimeoutError("the write's time ran out after part of it was sent")
        if left is not None and self.sock is not None:
            # a receive sets its own wait again (``_EndingSocket``), or, with no end, gets the
            # request's wait back below
            self.sock.settimeout(min(self._wait, left))
        self._sent_any = True
        super().send(data)
        if left is not None and self._end is None and self.sock is not None:
            self.sock.settimeout(self._wait)  # a send cutoff only: the answer keeps its wait

    def connect(self) -> None:
        read_timeout = self.timeout
        wait = read_timeout if isinstance(read_timeout, (int, float)) else READ_TIMEOUT
        connect_wait = CONNECT_TIMEOUT
        if self._end is not None:
            connect_wait = min(connect_wait, max(self._end - self._clock(), 0.001))
        until = self._clock() + connect_wait
        sock: Optional[socket.socket] = None
        failed: OSError = ConnectionRefusedError("no loopback address to connect to")
        for address in loopback_addresses(self.host):
            left = until - self._clock()
            if left <= 0:
                raise _ConnectTimeout("connecting to CAO timed out")
            try:
                # a number: ``create_connection`` resolves nothing for it
                sock = socket.create_connection((address, self.port), timeout=left)
                break
            except socket.timeout:
                raise _ConnectTimeout("connecting to CAO timed out") from None
            except OSError as exc:
                failed = exc  # the next number, as ``create_connection`` does for a name
        if sock is None:
            raise failed
        if not _is_loopback(str(sock.getpeername()[0])):
            sock.close()
            raise ConnectionRefusedError("peer is not on loopback")
        if self._end is not None:
            ending = _EndingSocket(sock.family, sock.type, sock.proto, fileno=sock.detach())
            ending.end, ending.wait, ending.clock = self._end, wait, self._clock
            sock = ending
        sock.settimeout(wait)
        self._wait, self.sock = wait, sock


class _LoopbackHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_LoopbackConnection, req)


class _NumberedHandler(urllib.request.HTTPHandler):
    """The ``loopback_numbers`` handler: each request's bounds go to its connection."""

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        bounds = getattr(req, "cao_bounds", {})  # set by ``CaoClient._request``
        return self.do_open(functools.partial(_NumberedConnection, **bounds), req)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def build_opener(*, numbers: bool = False) -> urllib.request.OpenerDirector:
    """An opener with no proxies, no redirects, loopback-only connections and no cookies. With
    ``numbers`` (the ``loopback_numbers`` option) it connects to resolved loopback numbers."""
    handler = _NumberedHandler() if numbers else _LoopbackHandler()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), handler, _NoRedirect())


def cao_session_name(bare: str) -> str:
    """``payments-fix`` -> ``cao-payments-fix``. Always adds the prefix: a bare name that itself
    starts with ``cao-`` names a different session (``cao-cao-...``), never the one without it."""
    name = SESSION_PREFIX + bare if isinstance(bare, str) else ""
    if _CAO_NAME_RE.fullmatch(name) is None:
        raise ShelfError("invalid_request", "invalid session name")
    return name


def check_cao_name(name: Any) -> str:
    """A full CAO session name (``cao-...``), validated before it goes into a URL."""
    if not isinstance(name, str) or _CAO_NAME_RE.fullmatch(name) is None:
        raise ShelfError("invalid_request", "invalid session name")
    return name


def check_terminal_id(tid: Any) -> str:
    if not isinstance(tid, str) or _TERMINAL_ID_RE.fullmatch(tid) is None:
        raise ShelfError("invalid_request", "invalid terminal id")
    return tid


class CaoClient:
    """Reads from CAO. ``opener`` is anything with ``open(request, timeout=...)``."""

    ALLOWED_METHODS: FrozenSet[str] = frozenset({"GET"})
    #: A write's expiry (on ``monotonic``): every call of this client ends by it, and one that
    #: cannot start by it is not made (``RequestExpired``). Set by ``Actions`` for a host door's
    #: write; None otherwise.
    end: Optional[float] = None
    #: A cutoff (on ``monotonic``) for the start of a call's send only: past it before any byte
    #: went out (also when the connect ended after it), nothing is sent (``RequestExpired``),
    #: while the answer keeps its own time (``end``, or none). Set by ``Actions`` for the post of
    #: an ask or an answer with a check deadline (Copilot 5071032123, 5071389570); None otherwise.
    send_by: Optional[float] = None
    monotonic: Callable[[], float] = staticmethod(time.monotonic)

    def __init__(
        self,
        base_url: str,
        opener: Optional[Any] = None,
        *,
        observer: Optional[Callable[[str, str], None]] = None,
        loopback_numbers: bool = False,
        connect_timeout_not_sent: bool = False,
    ) -> None:
        # ``loopback_numbers``: the host option of that name (``options.HostOptions``)
        self.base_url = validate_cao_url(base_url, once=loopback_numbers)
        self._opener = opener if opener is not None else build_opener(numbers=loopback_numbers)
        self._observer = observer
        # A host option (the Hermes host sets it): a connection not made within CONNECT_TIMEOUT is
        # ``cao_unreachable`` with nothing sent. Off, it is the ``cao_timeout`` of a read timeout.
        self._connect_timeout_not_sent = connect_timeout_not_sent

    # ------------------------------------------------------------------ transport
    def _request(
        self,
        method: str,
        path: str,
        query: Optional[Mapping[str, Any]] = None,
        *,
        body: Optional[Any] = None,
        read_timeout: float = READ_TIMEOUT,
        within: Optional[float] = None,
    ) -> Any:
        """One call. ``within``: the seconds it must end in, the connect, the headers and the whole
        body together (not only each socket wait); none left: no call, ``cao_timeout``."""
        if method not in self.ALLOWED_METHODS:
            raise ShelfError("internal", "this client may not send that kind of request")
        now = self.monotonic()
        expiry = self.end
        cutoff = expiry  # the send's: the earlier of the expiry and ``send_by``
        if self.send_by is not None:
            cutoff = self.send_by if expiry is None else min(expiry, self.send_by)
        if cutoff is not None and now >= cutoff:
            raise RequestExpired()
        end = expiry
        if within is not None:
            if within <= 0:
                raise self._transport_error(TimeoutError("no time left for the read"))
            end = now + within if end is None else min(end, now + within)
        if end is not None:
            read_timeout = min(read_timeout, end - now)
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(
                [(k, str(v)) for k, v in query.items() if v is not None],
                quote_via=urllib.parse.quote,
            )
        data = None
        headers = {"Accept": "application/json", "User-Agent": "cao-shelf"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        if end is not None or cutoff is not None:
            # read by the loopback handler's connection
            setattr(req, "cao_bounds", {"end": end, "expiry": cutoff, "clock": self.monotonic})
        if self._observer is not None:
            self._observer(method, path)
        try:
            resp = self._opener.open(req, timeout=read_timeout)
            try:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
            finally:
                resp.close()
        except urllib.error.HTTPError as exc:
            exc.close()
            raise self._http_error(exc.code, exc.headers) from None
        except urllib.error.URLError as exc:
            raise self._transport_error(exc.reason) from None
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise self._transport_error(exc) from None
        if end is not None and self.monotonic() > end:
            # an opener that is not the loopback one (a test's), or the last bytes came too late
            raise self._transport_error(TimeoutError("the read's time ran out"))
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ShelfError("cao_error", "CAO answered with more data than this app accepts")
        try:
            return json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            raise ShelfError(
                "cao_incompatible", "CAO answered with something that is not JSON"
            ) from None

    def _transport_error(self, reason: Any) -> ShelfError:
        if isinstance(reason, _SendExpired):
            return RequestExpired()
        if isinstance(reason, ConnectTimeout) and not self._connect_timeout_not_sent:
            return ShelfError("cao_timeout", "CAO did not answer in time")
        if isinstance(reason, _ConnectTimeout) and self._connect_timeout_not_sent:
            reason = ConnectTimeout("CAO did not accept the connection in time")
        if isinstance(reason, (TimeoutError, socket.timeout)):
            late = ShelfError("cao_timeout", "CAO did not answer in time")
            # a connect that timed out is before the request; a read that timed out is not proof
            late.not_sent = isinstance(reason, _ConnectTimeout)
            return late
        err = ShelfError("cao_unreachable", "CAO is not reachable")
        # A refused connection, or one not made in time, happens before the request is sent. A
        # reset or a disconnect can come after CAO read it, so only these prove nothing was sent.
        err.not_sent = isinstance(reason, (ConnectionRefusedError, ConnectTimeout))
        return err

    @staticmethod
    def _http_error(code: int, headers: Any = None) -> ShelfError:
        if code in (401, 403):
            return ShelfError("cao_auth_required", "CAO requires authentication")
        if code == 404:
            return ShelfError("not_found", "CAO does not know that session or terminal")
        if 300 <= code < 400:
            return ShelfError("cao_error", "CAO answered with a redirect, which is refused")
        detail: Dict[str, Any] = {"cao_status": code}
        err = ShelfError("cao_error", f"CAO answered {code}", detail=detail)
        # read by a Start with ``start_error_reasons`` (``actions._start_error``)
        err._cao_start_failure = extract_cao_start_failure(headers)  # type: ignore[attr-defined]
        return err

    # ------------------------------------------------------------------ reads
    def health(self) -> Dict[str, Any]:
        data = self._request("GET", "/health")
        if not isinstance(data, dict):
            raise ShelfError("cao_incompatible", "CAO /health is not an object")
        return data

    def list_sessions(self) -> List[Dict[str, Any]]:
        data = self._request("GET", "/sessions")
        if not isinstance(data, list):
            raise ShelfError("cao_incompatible", "CAO /sessions is not a list")
        return [
            r for r in data[:MAX_SESSIONS] if isinstance(r, dict) and isinstance(r.get("name"), str)
        ]

    def get_session(self, cao_name: str, *, within: Optional[float] = None) -> Dict[str, Any]:
        """One session. ``within``: the seconds the whole read must end in (an ask's checks)."""
        name = check_cao_name(cao_name)
        data = self._request("GET", f"/sessions/{name}", within=within)
        terminals = data.get("terminals") if isinstance(data, dict) else None
        if not isinstance(terminals, list):
            raise ShelfError("cao_incompatible", "CAO session has no terminals list")
        data["terminals"] = [t for t in terminals[:MAX_TERMINALS] if isinstance(t, dict)]
        return data  # type: ignore[no-any-return]

    def get_terminal(
        self,
        terminal_id: str,
        *,
        read_timeout: float = READ_TIMEOUT,
        within: Optional[float] = None,
    ) -> Dict[str, Any]:
        """One terminal. ``read_timeout`` can be shorter than the usual wait; ``within``: the
        seconds the whole read must end in (an ask's checks)."""
        tid = check_terminal_id(terminal_id)
        data = self._request("GET", f"/terminals/{tid}", read_timeout=read_timeout, within=within)
        if not isinstance(data, dict):
            raise ShelfError("cao_incompatible", "CAO terminal is not an object")
        return data

    def get_output(
        self, terminal_id: str, mode: str = "full", *, within: Optional[float] = None
    ) -> str:
        """A terminal's output. ``within``: the seconds the whole read must end in (an answer's
        checks with a budget)."""
        tid = check_terminal_id(terminal_id)
        if mode not in _OUTPUT_MODES:
            raise ShelfError("invalid_request", "invalid output mode")
        data = self._request("GET", f"/terminals/{tid}/output", {"mode": mode}, within=within)
        text = data.get("output") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise ShelfError("cao_incompatible", "CAO output has no text")
        return text

    def inbox_messages(
        self,
        terminal_id: str,
        *,
        limit: int = 100,
        order: str = "desc",
        sender_id: Optional[str] = None,
        within: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        tid = check_terminal_id(terminal_id)
        if order not in ("asc", "desc") or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ShelfError("invalid_request", "invalid inbox query")
        if sender_id is not None:
            check_terminal_id(sender_id)
        data = self._request(
            "GET",
            f"/terminals/{tid}/inbox/messages",
            {"limit": limit, "order": order, "sender_id": sender_id},
            within=within,
        )
        if not isinstance(data, list):
            raise ShelfError("cao_incompatible", "CAO inbox is not a list")
        return [r for r in data[:100] if isinstance(r, dict)]

    def profile_allowance(self, name: str, read_timeout: float = READ_TIMEOUT) -> int:
        """CAO's ``start_allowance_seconds`` for a Start of profile ``name``
        (``GET /agents/profiles/{name}/start-allowance``, in CAO releases after 2.8.0): how long
        CAO's own clients wait for ``POST /sessions``. Anything else raises, a refused read as any
        other and an answer without the number as ``cao_incompatible``: a Start is never sized
        from a guess. (The ``provider_init_timeout`` that answer says is not the one a failed
        Start names: CAO's start failure says the value its provider's wait read, pr-review F4 on
        c2aa71df.)"""
        if not name or len(name) > 200:
            raise ShelfError("invalid_request", "agent_profile must be 1 to 200 characters")
        path = "/agents/profiles/" + urllib.parse.quote(name, safe="") + "/start-allowance"
        data = self._request("GET", path, read_timeout=read_timeout)
        value = (
            start_allowance_value(data.get("start_allowance_seconds"))
            if isinstance(data, dict)
            else None
        )
        if value is None:
            raise ShelfError("cao_incompatible", "CAO did not say how long the start may take")
        return value

    def list_profiles(self) -> List[Dict[str, Any]]:
        data = self._request("GET", "/agents/profiles")
        if not isinstance(data, list):
            raise ShelfError("cao_incompatible", "CAO profiles is not a list")
        return [
            r for r in data[:MAX_PROFILES] if isinstance(r, dict) and isinstance(r.get("name"), str)
        ]
