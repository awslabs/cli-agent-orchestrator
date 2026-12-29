"""A write that went to CAO, with no answer from CAO: ``result_unknown``, never an ordinary failure.

PR #2040 review (Copilot 5058557026, 5055321400). Ask, answer and start answer ``result_unknown``
when the request went out and CAO's answer did not come (a read timeout, a connection lost after
the send): CAO may have done it, so the page must not offer the same write again as if nothing
happened. A stop reports the outcome ``unknown`` for that session. A failure that proves nothing was
sent (a refused connection, a connect that timed out, an HTTP answer) keeps its own code. This is
the ``result_unknown`` option, which the Hermes host turns on for its REST routes and plugin RPC
(``HERMES_OPTIONS``). Kiro Crew's server turns it off: its writes answer as they always did (the
last tests here, and main's own tests).
"""

from __future__ import annotations

import http.client
import socket
import urllib.error
from pathlib import Path
from typing import Any, Dict, List

import pytest
from cao_shelf import actions, cao
from cao_shelf.errors import (
    ANSWER_UNKNOWN_MESSAGE,
    ASK_UNKNOWN_MESSAGE,
    HTTP_STATUS,
    START_UNKNOWN_MESSAGE,
    ShelfError,
)
from cao_shelf_support import HERMES_OPTIONS, ActionsRig
from cao_shelf_support import validate_hermes as validate

WAITING = "b94da5c6"
ASK = {"message": "how is it going?", "conductor_id": "b2ce9908"}
INBOX = "/terminals/b2ce9908/inbox/messages"


@pytest.fixture
def rig(tmp_path: Path) -> ActionsRig:
    return ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()


def err(fn: Any, *a: Any) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        fn(*a)
    return exc.value


def after_send(rig: ActionsRig, method: str, path_end: str, exc: BaseException) -> None:
    """CAO gets the request and does it; then its answer does not come (``exc``)."""
    real = rig.opener.open

    def open_(req: Any, timeout: float = 0) -> Any:
        if req.get_method() == method and req.full_url.split("?")[0].endswith(path_end):
            real(req, timeout=timeout)
            raise exc
        return real(req, timeout=timeout)

    rig.opener.open = open_  # type: ignore[method-assign]


def before_send(rig: ActionsRig, method: str, path_end: str, exc: BaseException) -> None:
    """The request never reaches CAO (``exc``)."""
    real = rig.opener.open

    def open_(req: Any, timeout: float = 0) -> Any:
        if req.get_method() == method and req.full_url.split("?")[0].endswith(path_end):
            raise exc
        return real(req, timeout=timeout)

    rig.opener.open = open_  # type: ignore[method-assign]


NO_ANSWER: List[BaseException] = [
    urllib.error.URLError(socket.timeout("timed out")),  # CAO read it and did not answer in time
    TimeoutError("timed out"),
    ConnectionResetError(104, "reset"),
    http.client.RemoteDisconnected("closed"),
]


def test_result_unknown_is_a_code_of_the_contract() -> None:
    assert HTTP_STATUS["result_unknown"] == 502
    e = ShelfError("result_unknown", ASK_UNKNOWN_MESSAGE)
    assert e.retryable is False  # a host must not resend it by itself
    validate("errors.schema.json", e.envelope())


# -------------------------------------------------------------------------------------- ask
@pytest.mark.parametrize("exc", NO_ANSWER)
def test_an_ask_cao_got_without_an_answer_is_result_unknown(
    rig: ActionsRig, exc: BaseException
) -> None:
    after_send(rig, "POST", INBOX, exc)
    e = err(rig.actions.ask, "payments-fix", ASK)
    assert (e.code, e.message) == ("result_unknown", ASK_UNKNOWN_MESSAGE)
    assert rig.cao.count("POST", INBOX) == 1  # CAO has it


def test_an_ask_cao_refused_is_an_ordinary_failure(rig: ActionsRig) -> None:
    before_send(rig, "POST", INBOX, urllib.error.URLError(ConnectionRefusedError(111, "refused")))
    assert err(rig.actions.ask, "payments-fix", ASK).code == "cao_unreachable"
    assert rig.cao.count("POST", INBOX) == 0


def test_an_ask_cao_answered_with_an_error_is_an_ordinary_failure(rig: ActionsRig) -> None:
    real = rig.cao._route

    def refused(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "POST" and path == INBOX:
            return 500, {"detail": "x"}
        return real(method, path, query, body)

    rig.cao._route = refused  # type: ignore[method-assign]
    assert err(rig.actions.ask, "payments-fix", ASK).code == "cao_error"


def test_an_ask_whose_checks_take_too_long_sends_nothing(rig: ActionsRig) -> None:
    """5055321400: the checks before the inbox post are bounded, so the page's deadline is an upper
    bound for the post: once ASK_CHECK_SECONDS have passed, nothing is sent."""
    real = rig.actions._writer

    def slow_writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str, **kw: Any) -> Any:
            rig.mono += actions.ASK_CHECK_SECONDS + 0.5  # the checks ran past their time
            return get_session(name, **kw)

        w.get_session = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = slow_writer  # type: ignore[method-assign]
    e = err(rig.actions.ask, "payments-fix", ASK)
    assert e.code == "cao_timeout" and e.not_sent is True
    assert "nothing was sent" in e.message
    assert rig.cao.count("POST", INBOX) == 0


def test_an_ask_whose_checks_end_in_time_is_posted(rig: ActionsRig) -> None:
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str, **kw: Any) -> Any:
            rig.mono += actions.ASK_CHECK_SECONDS - 0.5
            return get_session(name, **kw)

        w.get_session = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    assert rig.actions.ask("payments-fix", ASK)["accepted"] is True


# ----------------------------------------------------------------------------------- answer
def answer_body(rig: ActionsRig) -> Dict[str, Any]:
    token = rig.actions.prompt(WAITING)["prompt_token"]
    return {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": token}


@pytest.mark.parametrize("exc", NO_ANSWER)
def test_an_answer_cao_got_without_an_answer_is_result_unknown_and_not_typed_again(
    rig: ActionsRig, exc: BaseException
) -> None:
    body = answer_body(rig)
    after_send(rig, "POST", "/input", exc)
    e = err(rig.actions.answer, WAITING, body)
    assert (e.code, e.message) == ("result_unknown", ANSWER_UNKNOWN_MESSAGE)
    rig.cao.set_status(WAITING, "waiting_user_answer")
    assert err(rig.actions.answer, WAITING, answer_body(rig)).code == "already_answered"


def test_an_answer_whose_failure_comes_late_is_guarded_from_when_it_came(rig: ActionsRig) -> None:
    """Copilot 5083180540: an ``/input`` whose answer trickles for longer than
    ``ANSWERED_SECONDS`` and then fails is ``result_unknown``. The page lets the prompt be answered
    again on that reply, so the guard counts from when the failure came, not from before the send:
    the same prompt read just after is still ``already_answered``."""
    body = answer_body(rig)
    real = rig.opener.open

    def open_(req: Any, timeout: float = 0) -> Any:
        if req.get_method() == "POST" and req.full_url.split("?")[0].endswith("/input"):
            real(req, timeout=timeout)
            rig.now += actions.ANSWERED_SECONDS + 5  # the answer trickles in, then breaks
            raise socket.timeout("timed out")
        return real(req, timeout=timeout)

    rig.opener.open = open_  # type: ignore[method-assign]
    assert err(rig.actions.answer, WAITING, body).code == "result_unknown"
    rig.opener.open = real  # type: ignore[method-assign]
    rig.cao.set_status(WAITING, "waiting_user_answer")
    assert err(rig.actions.answer, WAITING, answer_body(rig)).code == "already_answered"


def test_an_answer_cao_refused_is_an_ordinary_failure(rig: ActionsRig) -> None:
    body = answer_body(rig)
    before_send(rig, "POST", "/input", urllib.error.URLError(ConnectionRefusedError(111, "x")))
    assert err(rig.actions.answer, WAITING, body).code == "cao_unreachable"


# ------------------------------------------------------------------------------------ start
START = {"idempotency_key": "k" * 16, "agent_profile": "developer", "working_directory": "/w"}


@pytest.mark.parametrize("exc", NO_ANSWER)
def test_a_start_cao_got_without_an_answer_is_result_unknown(
    rig: ActionsRig, exc: BaseException
) -> None:
    after_send(rig, "POST", "/sessions", exc)
    e = err(rig.actions.start, dict(START))
    assert (e.code, e.message) == ("result_unknown", START_UNKNOWN_MESSAGE)
    # CAO's request key does not outlive a deleted first session (terminal_service.py), so a
    # same-key retry is not safe: the text sends the user to the shelf, and claims no retry
    assert e.message.endswith("Check the shelf before you start it again.")
    assert "same request key" not in e.message and "at most one" not in e.message


def test_a_start_cao_refused_is_an_ordinary_failure(rig: ActionsRig) -> None:
    before_send(rig, "POST", "/sessions", urllib.error.URLError(ConnectionRefusedError(111, "x")))
    assert err(rig.actions.start, dict(START)).code == "cao_unreachable"


# ------------------------------------------------------------------------------------- stop
def test_a_stop_cao_got_without_an_answer_is_unknown_and_halts_the_rest(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    plan = rig.actions.stop_plan({"scope": "named", "sessions": ["ci-flakes", "infra-audit"]})
    after_send(rig, "DELETE", "cao-ci-flakes", urllib.error.URLError(socket.timeout("timed out")))
    items = [
        {"name": s["name"], "last_active": s["last_active"]}
        for s in plan["sessions"]
        if s["name"] in ("ci-flakes", "infra-audit")
    ]
    got = rig.actions.stop_execute({"plan_id": plan["plan_id"], "sessions": items})
    validate("actions.schema.json", got, "StopExecuteResponse")
    by_name = {r["name"]: r for r in got["results"]}
    assert by_name["ci-flakes"]["outcome"] == "unknown"
    assert "next read" in by_name["ci-flakes"]["message"]
    assert by_name["infra-audit"]["outcome"] == "failed"  # not attempted: CAO stopped answering
    assert rig.cao.deletes() == ["cao-ci-flakes"]


# -------------------------------------------------------------------------- connect timeout
def test_a_connect_that_timed_out_proves_nothing_was_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A timeout while connecting is before the request: an ordinary, retryable cao_timeout."""

    def no_connect(*a: Any, **k: Any) -> Any:
        raise socket.timeout("timed out")

    monkeypatch.setattr(cao.socket, "create_connection", no_connect)
    client = cao.CaoClient("http://127.0.0.1:9889", loopback_numbers=True)
    with pytest.raises(ShelfError) as exc:
        client.health()
    assert exc.value.code == "cao_timeout" and exc.value.not_sent is True
    # a read timeout is not proof: the request may have gone out
    read = cao.CaoClient._transport_error(socket.timeout("timed out"))
    assert read.code == "cao_timeout" and read.not_sent is False


# ------------------------------------------------------------------------- without the option
@pytest.fixture
def kiro(tmp_path: Path) -> ActionsRig:
    """Kiro Crew's server: no host option on."""
    return ActionsRig(tmp_path, "busy").warm()


@pytest.mark.parametrize(
    "exc, code",
    [
        (urllib.error.URLError(socket.timeout("timed out")), "cao_timeout"),
        (ConnectionResetError(104, "reset"), "cao_unreachable"),
    ],
)
def test_without_the_option_a_write_with_no_answer_keeps_its_transport_code(
    kiro: ActionsRig, exc: BaseException, code: str
) -> None:
    after_send(kiro, "POST", INBOX, exc)
    assert err(kiro.actions.ask, "payments-fix", ASK).code == code
    after_send(kiro, "POST", "/sessions", exc)
    assert err(kiro.actions.start, START).code == code


def test_without_the_option_an_ask_has_no_check_budget(kiro: ActionsRig) -> None:
    real = kiro.actions._writer

    def slow_writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str, **kw: Any) -> Any:
            assert kw == {}  # each call is made as it always was, with no bound
            kiro.mono += actions.ASK_CHECK_SECONDS + 0.5
            return get_session(name)

        w.get_session = slow  # type: ignore[method-assign]
        return w

    kiro.actions._writer = slow_writer  # type: ignore[method-assign]
    assert kiro.actions.ask("payments-fix", ASK)["accepted"] is True
