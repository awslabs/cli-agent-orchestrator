"""A9, A10, A11: ask, prompt and answer, start. Answers go to ``/input`` and never to the inbox."""

from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
from pathlib import Path
from typing import Any, Dict, List

import cao_shelf_support as sup
import pytest
from cao_shelf import prompts
from cao_shelf.errors import ShelfError
from cao_shelf_support import ActionsRig, validate

WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day


@pytest.fixture
def rig(tmp_path: Path) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy").warm()
    real = r.cao._route

    def guarded(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if (
            method == "POST"
            and path.endswith("/inbox/messages")
            and query.get("sender_id") != "cao-shelf"
        ):
            raise AssertionError("an answer reached the inbox route")
        return real(method, path, query, body)

    r.cao._route = guarded  # type: ignore[method-assign]
    return r


def err(fn: Any, *a: Any) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        fn(*a)
    return exc.value


ANSWER = {"answer": "y", "expect_status": "waiting_user_answer"}
SOME_TOKEN = "-:" + "0" * 32  # well-formed; matches no prompt


def answer_body(rig: ActionsRig, tid: str = WAITING, text: str = "y") -> Dict[str, Any]:
    """An answer to the prompt the page last read, as AnswerBox sends it."""
    token = rig.actions.prompt(tid)["prompt_token"]
    return {"answer": text, "expect_status": "waiting_user_answer", "prompt_token": token}


# ------------------------------------------------------------------------------------ prompt
def test_prompt_of_a_waiting_terminal_has_tail_and_suggestions(rig: ActionsRig) -> None:
    got = rig.actions.prompt(WAITING)
    validate("actions.schema.json", got, "PromptResponse")
    assert got["status"] == "waiting_user_answer" and got["provider"] == "mock_cli"
    assert got["tail"] == ["line one", "APPROVAL_REQUIRED: push to origin?"]
    assert got["suggested"] == [{"label": "Approve", "send": "y"}, {"label": "Deny", "send": "n"}]
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 1
    assert rig.cao.writes() == []


def test_prompt_of_a_terminal_that_is_not_waiting_reads_no_output(rig: ActionsRig) -> None:
    got = rig.actions.prompt("1b964846")
    assert got["status"] == "processing" and got["tail"] == [] and got["suggested"] == []
    assert rig.cao.count("GET", "/terminals/1b964846/output") == 0


def test_prompt_of_an_error_terminal_has_a_tail_but_no_suggestions(rig: ActionsRig) -> None:
    rig.cao.set_status(WAITING, "error")
    rig.cao.outputs[WAITING] = "boom\nERROR: mock failure injected\n"
    got = rig.actions.prompt(WAITING)
    assert (
        got["status"] == "error" and got["tail"][-1].startswith("ERROR") and got["suggested"] == []
    )


def test_prompt_tail_is_cleaned_cut_and_capped(rig: ActionsRig) -> None:
    lines = [f"row {i}" for i in range(50)]
    text = (
        "\n".join(lines) + "\n" + "z" * 1000 + "\x1b[31mred\x1b[0m\x1b]0;title\x07 \x00ctl\r\n\n\n"
    )
    rig.cao.outputs[WAITING] = text
    got = rig.actions.prompt(WAITING)
    assert len(got["tail"]) == 20 and got["tail"][0] == "row 31"
    assert all(len(line) <= 400 for line in got["tail"])
    assert got["tail"][-1] == "z" * 400
    joined = "".join(got["tail"])
    assert (
        "\x1b" not in joined
        and "\x00" not in joined
        and "\r" not in joined
        and "\x07" not in joined
    )
    assert got["suggested"] == []  # the last line is not a recognised prompt


def test_prompt_hostile_text_stays_text(rig: ActionsRig) -> None:
    rig.cao.outputs[WAITING] = "<img src=x onerror=alert(1)>\njavascript:alert(1)\n"
    got = rig.actions.prompt(WAITING)
    assert got["tail"] == ["<img src=x onerror=alert(1)>", "javascript:alert(1)"]
    assert got["suggested"] == []


def test_prompt_tail_is_kept_ten_seconds_only(rig: ActionsRig) -> None:
    rig.actions.prompt(WAITING)
    rig.now += 9
    rig.actions.prompt(WAITING)
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 1
    rig.now += 2
    rig.actions.prompt(WAITING)
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 2


def test_prompt_errors(rig: ActionsRig) -> None:
    assert err(rig.actions.prompt, "ffffffff").code == "not_found"
    assert err(rig.actions.prompt, "../../x").code == "invalid_request"


# ---------------------------------------------------------------------------------- the shapes
@pytest.mark.parametrize(
    "tail,expected",
    [
        (["APPROVAL_REQUIRED: push to origin?"], True),
        (["x", "APPROVAL_REQUIRED: x", ""], True),
        (["APPROVAL_REQUIRED:"], False),
        (["APPROVAL_REQUIRED: "], False),
        (["approval_required: push"], False),
        (["Do you want to proceed? (y/n)"], False),
        (["1. Yes", "2. No"], False),
        (["APPROVAL_REQUIRED: a", "something else after"], False),
        ([], False),
    ],
)
def test_only_recorded_prompt_shapes_get_buttons(tail: List[str], expected: bool) -> None:
    got = prompts.suggest(tail, "mock_cli")
    assert bool(got) is expected
    if expected:
        assert [s["send"] for s in got] == ["y", "n"]
        assert all(len(s["send"]) <= 20 for s in got) and len(got) <= 4


# ------------------------------------------------------------------------------------ answer
def test_answer_goes_to_input_and_never_to_the_inbox(rig: ActionsRig) -> None:
    got = rig.actions.answer(WAITING, answer_body(rig))
    assert got == {"delivered": True, "terminal_id": WAITING}
    validate("actions.schema.json", got, "AnswerResponse")
    posts = [c for c in rig.cao.calls if c[0] == "POST"]
    assert posts == [("POST", f"/terminals/{WAITING}/input", {"message": "y"})]
    assert not [c for c in rig.cao.calls if "inbox" in c[1] and c[0] == "POST"]
    assert rig.cao.terminals[WAITING]["status"] == "completed"  # it left waiting


def test_answer_rechecks_the_status_first(rig: ActionsRig) -> None:
    rig.cao.set_status(WAITING, "idle")
    e = err(rig.actions.answer, WAITING, dict(ANSWER, prompt_token=SOME_TOKEN))
    assert (e.code, e.http_status, e.detail) == ("not_waiting", 409, {"status": "idle"})
    assert rig.cao.writes() == []
    for status in ("processing", "completed", "error"):
        rig.cao.set_status(WAITING, status)
        e = err(rig.actions.answer, WAITING, dict(ANSWER, prompt_token=SOME_TOKEN))
        assert e.code == "not_waiting"
    assert rig.cao.writes() == []


def test_answer_text_survives_url_encoding_exactly(rig: ActionsRig) -> None:
    text = "y & n=1 #frag ?q=1 é 日本\nsecond line"
    rig.actions.answer(WAITING, answer_body(rig, text=text))
    assert rig.cao.calls[-1][2] == {"message": text}


def test_answer_carries_no_sender_or_orchestration_type(rig: ActionsRig) -> None:
    rig.actions.answer(WAITING, answer_body(rig))
    assert set(rig.cao.calls[-1][2]) == {"message"}


_T = {"prompt_token": SOME_TOKEN}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"answer": "y", **_T},
        {"expect_status": "waiting_user_answer", **_T},
        {"answer": "", "expect_status": "waiting_user_answer", **_T},
        {"answer": "y", "expect_status": "idle", **_T},
        {"answer": "y", "expect_status": "waiting_user_answer", "extra": 1, **_T},
        {"answer": 1, "expect_status": "waiting_user_answer", **_T},
        {"answer": "x" * 2001, "expect_status": "waiting_user_answer", **_T},
        {"answer": "y\x00", "expect_status": "waiting_user_answer", **_T},
        {
            "answer": "日" * 2000,
            "expect_status": "waiting_user_answer",
            **_T,
        },  # too long once encoded
        # the prompt token: required, and only the shape prompt() returns
        {"answer": "y", "expect_status": "waiting_user_answer"},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": None},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": ""},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": "5"},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": "x:" + "0" * 32},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": "5:" + "A" * 32},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": "5:" + "0" * 33},
        {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": "5.6:" + "0" * 32},
    ],
)
def test_answer_validation_sends_nothing(rig: ActionsRig, body: Dict[str, Any]) -> None:
    assert err(rig.actions.answer, WAITING, body).code == "invalid_request"
    assert rig.cao.writes() == []


def test_answer_for_bad_or_missing_terminals(rig: ActionsRig) -> None:
    body = dict(ANSWER, prompt_token=SOME_TOKEN)
    assert err(rig.actions.answer, "../x", body).code == "invalid_request"
    assert err(rig.actions.answer, "ffffffff", body).code == "not_found"
    assert rig.cao.writes() == []


def test_answer_when_cao_blocks_the_input_is_cao_error_without_text(rig: ActionsRig) -> None:
    real = rig.cao._route

    def blocked(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "POST" and path.endswith("/input"):
            return 409, {"detail": sup.SENTINEL}
        return real(method, path, query, body)

    body = answer_body(rig)
    rig.cao._route = blocked  # type: ignore[method-assign]
    e = err(rig.actions.answer, WAITING, body)
    assert e.code == "cao_error" and sup.SENTINEL not in json.dumps(e.envelope())


def test_answer_logs_nothing_sensitive(rig: ActionsRig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig.cao.outputs[WAITING] = f"{sup.SENTINEL}\nAPPROVAL_REQUIRED: {sup.SENTINEL}\n"
    rig.actions.answer(WAITING, answer_body(rig, text=sup.SENTINEL))
    assert sup.SENTINEL not in "\n".join(r.getMessage() for r in caplog.records)


# ------------------------------------------------------------- the answer reaches the prompt read
def changed(rig: ActionsRig, body: Dict[str, Any]) -> None:
    before = rig.cao.count("POST", f"/terminals/{WAITING}/input")
    e = err(rig.actions.answer, WAITING, body)
    assert (e.code, e.http_status, e.retryable) == ("prompt_changed", 409, False)
    validate("errors.schema.json", e.envelope())
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == before  # nothing typed


def already(rig: ActionsRig, body: Dict[str, Any]) -> None:
    before = rig.cao.count("POST", f"/terminals/{WAITING}/input")
    e = err(rig.actions.answer, WAITING, body)
    assert (e.code, e.http_status, e.retryable) == ("already_answered", 409, False)
    validate("errors.schema.json", e.envelope())
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == before  # nothing typed


def test_prompt_returns_a_token_only_while_waiting(rig: ActionsRig) -> None:
    rig.cao.terminals[WAITING]["status_generation"] = 41
    rig.cao.terminals[WAITING]["output_generation"] = 44
    got = rig.actions.prompt(WAITING)
    validate("actions.schema.json", got, "PromptResponse")
    assert re.fullmatch(r"41:[0-9a-f]{32}", got["prompt_token"])
    del rig.cao.terminals[WAITING]["status_generation"]
    del rig.cao.terminals[WAITING]["output_generation"]
    assert re.fullmatch(r"-:[0-9a-f]{32}", rig.actions.prompt(WAITING)["prompt_token"])
    rig.cao.set_status(WAITING, "error")
    assert rig.actions.prompt(WAITING)["prompt_token"] is None
    assert rig.actions.prompt("1b964846")["prompt_token"] is None  # processing


def test_an_answer_to_question_a_is_not_sent_to_question_b(rig: ActionsRig) -> None:
    """Copilot P1 on #1676: A was answered elsewhere and the terminal now asks B."""
    rig.cao.outputs[WAITING] = "APPROVAL_REQUIRED: push to a branch?\n"
    seen_a = answer_body(rig)
    rig.cao.outputs[WAITING] = "APPROVAL_REQUIRED: force-push to main?\n"
    changed(rig, seen_a)
    # the next read shows B at once (no 10 s cache of A), and an answer to B goes through
    got = rig.actions.prompt(WAITING)
    assert got["tail"] == ["APPROVAL_REQUIRED: force-push to main?"]
    rig.actions.answer(WAITING, answer_body(rig))
    assert rig.cao.calls[-1] == ("POST", f"/terminals/{WAITING}/input", {"message": "y"})


def test_the_same_question_asked_again_is_a_new_prompt(rig: ActionsRig) -> None:
    """Identical text, but CAO earned the waiting status again at a later generation."""
    rig.cao.terminals[WAITING]["status_generation"] = 7
    first = answer_body(rig)
    rig.cao.terminals[WAITING]["status_generation"] = 9
    changed(rig, first)


def test_the_same_text_after_new_output_is_a_new_prompt(rig: ActionsRig) -> None:
    """Copilot P1 on #1688: CAO keeps status_generation on a waiting-to-waiting change
    (status_monitor: ``if detected == last: return False``). The whole-output digest moves."""
    rig.cao.terminals[WAITING].update(status_generation=7, output_generation=20)
    rig.cao.outputs[WAITING] = "ran: push to a branch\nAPPROVAL_REQUIRED: go?\n"
    first = answer_body(rig)
    rig.cao.terminals[WAITING]["output_generation"] = 23
    rig.cao.outputs[WAITING] = "ran: push to a branch\ny\nran: force-push\nAPPROVAL_REQUIRED: go?\n"
    changed(rig, first)


def test_a_repaint_of_the_same_screen_is_the_same_prompt(rig: ActionsRig) -> None:
    """pr-review F4 on #1688: output_generation can move while the text stays the same (a raw
    provider advances it on every chunk); an answer to the prompt on screen still goes
    through."""
    rig.cao.terminals[WAITING].update(status_generation=7, output_generation=20)
    body = answer_body(rig)
    rig.cao.terminals[WAITING]["output_generation"] = 21  # same bytes, drawn again
    assert rig.actions.answer(WAITING, body)["delivered"] is True


def test_a_change_outside_the_shown_lines_is_a_new_prompt(rig: ActionsRig) -> None:
    """Copilot P1 on #1688: the token hashes the whole output, not the 20 x 400 display tail."""
    target = "x" * 400
    rig.cao.outputs[WAITING] = f"APPROVAL_REQUIRED: delete {target}-staging?\n"
    first = answer_body(rig)
    shown = rig.actions.prompt(WAITING)["tail"]
    rig.cao.outputs[WAITING] = f"APPROVAL_REQUIRED: delete {target}-production?\n"
    rig.now += 11  # past the 10 s cache, so the next read is fresh
    assert rig.actions.prompt(WAITING)["tail"] == shown  # the page shows the same text...
    changed(rig, first)  # ...and the old answer still does not go through
    early = "".join(f"line {i}\n" for i in range(40))
    rig.cao.outputs[WAITING] = f"deploy to staging\n{early}APPROVAL_REQUIRED: go?\n"
    second = answer_body(rig)
    rig.cao.outputs[WAITING] = f"deploy to production\n{early}APPROVAL_REQUIRED: go?\n"
    changed(rig, second)  # the difference is above the last 20 lines


def test_the_check_reads_the_tail_again_and_not_the_cache(rig: ActionsRig) -> None:
    rig.cao.outputs[WAITING] = "APPROVAL_REQUIRED: one?\n"
    body = answer_body(rig)
    rig.cao.outputs[WAITING] = "APPROVAL_REQUIRED: two?\n"
    rig.now += 1  # well inside the 10 s the prompt keeps the old tail
    changed(rig, body)


def test_a_prompt_with_no_readable_text_cannot_be_answered(rig: ActionsRig) -> None:
    """Copilot P2 on #1688: the page would offer a box with no question in it."""
    from cao_shelf.actions import _output_digest, _prompt_token

    blank = "\n   \n\t\n"
    rig.cao.outputs[WAITING] = blank
    got = rig.actions.prompt(WAITING)
    assert got["status"] == "waiting_user_answer" and got["prompt_token"] is None
    # even the exact token of that blank screen is refused
    token = _prompt_token(None, _output_digest(blank))
    changed(rig, dict(ANSWER, prompt_token=token))


def test_a_prompt_is_answered_once(rig: ActionsRig) -> None:
    rig.cao.terminals[WAITING]["status_generation"] = 12
    body = answer_body(rig)
    rig.actions.answer(WAITING, body)
    rig.cao.set_status(WAITING, "waiting_user_answer")  # CAO has not seen the answer land yet
    already(rig, body)  # a double click, or a second tab, does not type it twice
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 1


def test_an_unchanged_prompt_can_be_answered_again_after_the_window(rig: ActionsRig) -> None:
    """pr-review F4 on #1688: an ignored answer must not block that prompt for good."""
    from cao_shelf.actions import ANSWERED_SECONDS

    body = answer_body(rig)
    rig.actions.answer(WAITING, body)
    rig.cao.set_status(WAITING, "waiting_user_answer")  # the provider ignored it, same screen
    rig.now += ANSWERED_SECONDS - 1
    already(rig, answer_body(rig))
    rig.now += 2
    rig.actions.answer(WAITING, answer_body(rig))
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 2


def test_two_answers_at_once_type_once(rig: ActionsRig) -> None:
    """pr-review F3 and Copilot P1 on #1688: the check, the send and the record are one step."""
    import threading

    body = answer_body(rig)
    real = rig.cao._route
    entered = threading.Event()
    release = threading.Event()

    def slow(method: str, path: str, query: Dict[str, str], raw: Any) -> Any:
        if method == "POST" and path.endswith("/input"):
            entered.set()
            assert release.wait(5)
            got = real(method, path, query, raw)
            rig.cao.set_status(WAITING, "waiting_user_answer")  # CAO has not seen it land yet
            return got
        return real(method, path, query, raw)

    rig.cao._route = slow  # type: ignore[method-assign]
    results: List[Any] = []

    def go() -> None:
        try:
            results.append(rig.actions.answer(WAITING, dict(body)))
        except Exception as exc:  # noqa: BLE001 - the test collects what each thread got
            results.append(exc)

    first = threading.Thread(target=go)
    second = threading.Thread(target=go)
    first.start()
    assert entered.wait(5)
    second.start()  # it waits for the terminal's lock while the first one types
    release.set()
    first.join(5)
    second.join(5)
    codes = sorted(getattr(r, "code", "delivered") for r in results)
    assert codes == ["already_answered", "delivered"]
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 1


@pytest.mark.parametrize(
    ("status", "detail", "code", "counts_as_answered"),
    [
        (504, None, "cao_error", True),  # CAO may have typed it before the gateway gave up
        (500, None, "cao_error", True),
        (409, {"detail": "blocked"}, "cao_error", False),  # CAO refused it: nothing was typed
        (422, None, "cao_error", False),
        # pr-review F3 on 5b09796d: these map to their own codes, and still count as not sent
        (401, None, "cao_auth_required", False),
        (403, None, "cao_auth_required", False),
        (404, None, "not_found", False),
    ],
)
def test_a_send_cao_may_have_typed_counts_as_answered(
    rig: ActionsRig, status: int, detail: Any, code: str, counts_as_answered: bool
) -> None:
    """Copilot on #1688: retrying after an ambiguous failure must not type the answer twice."""
    body = answer_body(rig)
    real = rig.cao._route
    calls = {"n": 0}

    def failing_once(method: str, path: str, query: Dict[str, str], raw: Any) -> Any:
        if method == "POST" and path.endswith("/input") and calls["n"] == 0:
            calls["n"] += 1
            return status, detail or {"detail": "x"}
        return real(method, path, query, raw)

    rig.cao._route = failing_once  # type: ignore[method-assign]
    assert err(rig.actions.answer, WAITING, body).code == code
    if counts_as_answered:
        already(rig, answer_body(rig))
    else:
        assert rig.actions.answer(WAITING, answer_body(rig))["delivered"] is True


def test_a_send_with_no_connection_can_be_retried(rig: ActionsRig) -> None:
    """The reads worked, then CAO refused the connection for /input: nothing was typed."""
    body = answer_body(rig)
    real = rig.opener.open
    refused = {"n": 0}

    def open_(req: Any, timeout: float = 0) -> Any:
        if req.get_method() == "POST" and req.full_url.split("?")[0].endswith("/input"):
            if refused["n"] == 0:
                refused["n"] += 1
                raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        return real(req, timeout=timeout)

    rig.opener.open = open_  # type: ignore[method-assign]
    assert err(rig.actions.answer, WAITING, body).code == "cao_unreachable"
    assert rig.actions.answer(WAITING, answer_body(rig))["delivered"] is True
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 1


@pytest.mark.parametrize(
    "after_send",
    [
        ConnectionResetError(104, "reset"),
        http.client.RemoteDisconnected("closed"),
        urllib.error.URLError(BrokenPipeError(32, "broken pipe")),
    ],
)
def test_a_connection_lost_after_the_send_counts_as_answered(
    rig: ActionsRig, after_send: Exception
) -> None:
    """Copilot P1 and pr-review F2 on #1688: CaoClient maps these to cao_unreachable, but CAO
    may have read the request first, so the prompt counts as answered."""
    body = answer_body(rig)
    real = rig.opener.open

    def open_(req: Any, timeout: float = 0) -> Any:
        if req.get_method() == "POST" and req.full_url.split("?")[0].endswith("/input"):
            real(req, timeout=timeout)  # CAO types it, then the connection goes
            raise after_send
        return real(req, timeout=timeout)

    rig.opener.open = open_  # type: ignore[method-assign]
    assert err(rig.actions.answer, WAITING, body).code == "cao_unreachable"
    rig.cao.set_status(WAITING, "waiting_user_answer")
    rig.opener.open = real  # type: ignore[method-assign]
    already(rig, answer_body(rig))
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 1


def test_an_unexpected_error_while_typing_counts_as_answered(rig: ActionsRig) -> None:
    """Not a ShelfError: the shelf cannot tell whether CAO typed it, so it does not retry."""
    body = answer_body(rig)
    real = rig.actions._writer

    class Boom(Exception):
        pass

    def writer() -> Any:
        w = real()

        def post_input(tid: str, message: str) -> None:
            raise Boom()

        w.post_input = post_input  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    with pytest.raises(Boom):
        rig.actions.answer(WAITING, body)
    rig.actions._writer = real  # type: ignore[method-assign]
    already(rig, answer_body(rig))


def test_the_per_terminal_lock_is_shared_while_used_and_dropped_after(rig: ActionsRig) -> None:
    """Copilot P1 and pr-review F3 on #1688: an entry is never swapped for a new lock while a
    caller waits on it, and it goes when the last caller leaves."""
    import threading

    class SeenLock:
        """A lock that says when a caller starts waiting on it, so the test waits on that
        signal instead of polling a count against the clock."""

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.waiting = threading.Event()

        def __enter__(self) -> "SeenLock":
            if not self._lock.acquire(blocking=False):
                self.waiting.set()
                self._lock.acquire()
            return self

        def __exit__(self, *exc: Any) -> None:
            self._lock.release()

    acts = rig.actions
    shared = SeenLock()
    acts._answer_locks["aaaaaaaa"] = (shared, 0)  # type: ignore[assignment]
    inside = threading.Event()
    leave = threading.Event()
    order: List[str] = []

    def first() -> None:
        with acts._answer_lock("aaaaaaaa"):
            order.append("first in")
            inside.set()
            assert leave.wait(5)
            order.append("first out")

    def second() -> None:
        with acts._answer_lock("aaaaaaaa"):
            order.append("second in")

    t1 = threading.Thread(target=first)
    t1.start()
    assert inside.wait(5)
    t2 = threading.Thread(target=second)
    t2.start()
    assert shared.waiting.wait(5)  # the second caller waits on the same lock, not a new one
    with acts._lock:
        assert acts._answer_locks["aaaaaaaa"] == (shared, 2)
    for i in range(300):  # many other terminals come and go meanwhile
        with acts._answer_lock(f"{i:08x}"):
            pass
    leave.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first in", "first out", "second in"]
    assert acts._answer_locks == {}


def test_answering_b_does_not_forget_a(rig: ActionsRig) -> None:
    """Copilot on 0b429739: with no generation, a screen that comes back byte-identical to A
    within the window must still refuse a stale answer for A, after B was answered."""
    screen_a = "ran: push to a branch\nAPPROVAL_REQUIRED: go?\n"
    rig.cao.outputs[WAITING] = screen_a
    stale_a = answer_body(rig)  # a second tab holds this
    assert rig.actions.answer(WAITING, answer_body(rig))["delivered"] is True

    rig.cao.set_status(WAITING, "waiting_user_answer")
    rig.cao.outputs[WAITING] = "ran: force-push\nAPPROVAL_REQUIRED: go?\n"
    assert rig.actions.answer(WAITING, answer_body(rig))["delivered"] is True

    rig.cao.set_status(WAITING, "waiting_user_answer")
    rig.cao.outputs[WAITING] = screen_a  # A again, byte for byte
    already(rig, stale_a)
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 2


def test_the_answered_record_drops_old_entries_first_and_never_all(rig: ActionsRig) -> None:
    """Copilot P2 on #1688: reaching the cap must not clear every live entry."""
    from cao_shelf.actions import ANSWERED_SECONDS, MAX_ANSWERED

    acts = rig.actions
    t0 = rig.now
    old, live, nxt = ("old00000", "-:" + "1" * 32), ("live0000", "-:" + "3" * 32), "-:" + "4" * 32
    acts._record_answer(*old, t0 - ANSWERED_SECONDS - 1)
    for i in range(MAX_ANSWERED - 1):
        acts._record_answer(f"{i:08x}", "-:" + "2" * 32, t0 + i * 0.001)
    acts._record_answer(*live, t0 + 1)
    assert old not in acts._answered  # expired: dropped first
    assert len(acts._answered) == MAX_ANSWERED
    acts._record_answer("next0000", nxt, t0 + 2)
    assert len(acts._answered) == MAX_ANSWERED  # one dropped, the oldest live one
    assert ("00000000", "-:" + "2" * 32) not in acts._answered and live in acts._answered


def test_the_prompt_cache_ends_at_a_new_generation(rig: ActionsRig) -> None:
    rig.cao.terminals[WAITING]["status_generation"] = 3
    rig.actions.prompt(WAITING)
    rig.actions.prompt(WAITING)
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 1
    rig.cao.terminals[WAITING]["status_generation"] = 4
    rig.actions.prompt(WAITING)
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 2
    rig.cao.terminals[WAITING]["output_generation"] = 9  # new output, same status
    rig.actions.prompt(WAITING)
    assert rig.cao.count("GET", f"/terminals/{WAITING}/output") == 3


# -------------------------------------------------------------------------------------- ask
def test_ask_posts_to_the_conductor_inbox_with_the_shelf_as_sender(rig: ActionsRig) -> None:
    got = rig.actions.ask(
        "payments-fix", {"message": "how is it going?", "conductor_id": "b2ce9908"}
    )
    validate("actions.schema.json", got, "AskResponse")
    assert got["accepted"] is True and got["terminal_id"] == "b2ce9908"
    posts = [c for c in rig.cao.calls if c[0] == "POST"]
    assert posts == [
        (
            "POST",
            "/terminals/b2ce9908/inbox/messages",
            {"sender_id": "cao-shelf", "message": "how is it going?"},
        )
    ]
    assert got["delivery"] in ("delivered", "pending")


def test_ask_rereads_the_session_before_writing(rig: ActionsRig) -> None:
    mark = len(rig.cao.calls)
    rig.actions.ask("payments-fix", {"message": "hi", "conductor_id": "b2ce9908"})
    kinds = [(m, p) for m, p, _ in rig.cao.calls[mark:]]
    assert kinds[0] == ("GET", "/sessions/cao-payments-fix") and kinds[1][0] == "POST"


def test_ask_conflict_sends_nothing(rig: ActionsRig) -> None:
    e = err(rig.actions.ask, "payments-fix", {"message": "hi", "conductor_id": "1b964846"})
    assert e.code == "conflict_changed" and rig.cao.writes() == []
    rig.cao.session_terminals("payments-fix").pop(0)  # the conductor went away
    e2 = err(rig.actions.ask, "payments-fix", {"message": "hi", "conductor_id": "b2ce9908"})
    assert e2.code == "conflict_changed" and rig.cao.writes() == []


def test_ask_unicode_and_encoding_limit(rig: ActionsRig) -> None:
    rig.actions.ask("payments-fix", {"message": "héllo 日本 & more", "conductor_id": "b2ce9908"})
    assert [c for c in rig.cao.calls if c[0] == "POST"][-1][2]["message"] == "héllo 日本 & more"
    long = {"message": "日" * 5000, "conductor_id": "b2ce9908"}
    n = len(rig.cao.writes())
    assert err(rig.actions.ask, "payments-fix", long).code == "invalid_request"
    assert len(rig.cao.writes()) == n


# ------------------------------------------------------------------------------------ start
def test_start_sends_the_profile_name_directory_key_and_message_body(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{1:032x}",
            "name": "fresh",
            "agent_profile": "developer",
            "provider": "mock_cli",
            "working_directory": "/work/example",
            "message": "hello there",
        }
    )
    validate("actions.schema.json", got, "StartResponse")
    assert got["session"] == "fresh"
    method, path, query = rig.cao.calls[-1]
    assert (method, path) == ("POST", "/sessions")
    assert query == {
        "agent_profile": "developer",
        "provider": "mock_cli",
        "session_name": "cao-fresh",
        "working_directory": "/work/example",
        "idempotency_key": f"{1:032x}",
    }
    assert json.loads(rig.cao.bodies[-1] or b"{}") == {"initial_message": "hello there"}
    assert 30.0 in rig.opener.timeouts  # start may take as long as the provider needs


def test_start_without_name_provider_or_message(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{2:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
            "provider": None,
            "message": None,
        }
    )
    assert got["session"] == "new-session" and len(got["conductor_id"]) == 8
    _, _, query = rig.cao.calls[-1]
    assert "provider" not in query and rig.cao.bodies[-1] in (None, b"")


def test_two_launches_with_two_dialog_keys_send_two_keys(rig: ActionsRig) -> None:
    """Replaces ``test_each_start_uses_a_fresh_idempotency_key``, which locked in the backend
    inventing a new key per call (so a retry double-launched). The key now comes from the dialog;
    the retry behaviour is in ``test_cao_shelf_review_fixes.py``."""
    rig.actions.start(
        {
            "idempotency_key": "a" * 20,
            "name": "one",
            "agent_profile": "d",
            "working_directory": "/w",
        }
    )
    rig.actions.start(
        {
            "idempotency_key": "b" * 20,
            "name": "two",
            "agent_profile": "d",
            "working_directory": "/w",
        }
    )
    keys = [q["idempotency_key"] for m, p, q in rig.cao.calls if p == "/sessions" and m == "POST"]
    assert keys == ["a" * 20, "b" * 20]


def test_start_with_model_sends_it_as_a_query_parameter(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{3:032x}",
            "name": "model-run",
            "agent_profile": "developer",
            "working_directory": "/w",
            "model": "claude-sonnet-4-6",
        }
    )
    validate("actions.schema.json", got, "StartResponse")
    _, _, query = rig.cao.calls[-1]
    assert query["model"] == "claude-sonnet-4-6"


def test_start_with_model_returns_model_honored(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{30:032x}",
            "name": "mh-true",
            "agent_profile": "developer",
            "working_directory": "/w",
            "model": "claude-sonnet-4-6",
        }
    )
    validate("actions.schema.json", got, "StartResponse")
    assert "model_honored" in got
    assert got["model_honored"] is True


@pytest.mark.parametrize(
    ("cao_says", "shelf_says"), [(False, False), ("absent", None), ("yes", None)]
)
def test_start_passes_on_what_cao_said_about_the_model(
    rig: ActionsRig, cao_says, shelf_says
) -> None:
    """CAO's ``model_honored`` goes to the page as it is; a missing or non-bool value becomes null."""
    rig.cao.model_honored = cao_says
    body = {
        "idempotency_key": f"{31:032x}",
        "name": "mh-said",
        "agent_profile": "developer",
        "working_directory": "/w",
        "model": "pinned-elsewhere",
    }
    got = rig.actions.start(body)
    validate("actions.schema.json", got, "StartResponse")
    assert got["model_honored"] is shelf_says
    # a retry of the same Start gets the first answer, with the same model_honored, and no new launch
    posts = [c for c in rig.cao.calls if c[0] == "POST" and c[1] == "/sessions"]
    rig.cao.model_honored = True
    again = rig.actions.start(body)
    assert again == got
    assert [c for c in rig.cao.calls if c[0] == "POST" and c[1] == "/sessions"] == posts


def test_start_without_model_omits_model_honored(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{31:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
        }
    )
    validate("actions.schema.json", got, "StartResponse")
    assert "model_honored" not in got


def test_start_with_null_model_omits_model_honored(rig: ActionsRig) -> None:
    got = rig.actions.start(
        {
            "idempotency_key": f"{32:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
            "model": None,
        }
    )
    validate("actions.schema.json", got, "StartResponse")
    assert "model_honored" not in got


def test_start_without_model_sends_no_model_parameter(rig: ActionsRig) -> None:
    rig.actions.start(
        {
            "idempotency_key": f"{4:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
        }
    )
    _, _, query = rig.cao.calls[-1]
    assert "model" not in query


def test_start_with_null_model_sends_no_model_parameter(rig: ActionsRig) -> None:
    rig.actions.start(
        {
            "idempotency_key": f"{5:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
            "model": None,
        }
    )
    _, _, query = rig.cao.calls[-1]
    assert "model" not in query


def test_start_model_too_long_is_refused(rig: ActionsRig) -> None:
    body = {
        "idempotency_key": f"{6:032x}",
        "agent_profile": "developer",
        "working_directory": "/w",
        "model": "a" * 129,
    }
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(body)
    assert exc.value.code == "invalid_request"
    assert "model" in exc.value.message and "length" in exc.value.message
    assert rig.cao.writes() == []


def test_start_model_bad_characters_refused_before_cao(rig: ActionsRig) -> None:
    for bad in ["has space", "semi;colon", "dollar$sign", "new\nline"]:
        body = {
            "idempotency_key": f"{7:032x}",
            "agent_profile": "developer",
            "working_directory": "/w",
            "model": bad,
        }
        with pytest.raises(ShelfError) as exc:
            rig.actions.start(body)
        assert exc.value.code == "invalid_request", bad
        assert "model" in exc.value.message and "format" in exc.value.message, bad
    assert rig.cao.writes() == []


# Samples that CAO's MODEL_ID_RE and shelf-core's MODEL_ID_PATTERN must both accept or both refuse.
_MODEL_ACCEPT = [
    "claude-sonnet-4-6",
    "o3",
    "vendor/model-name",
    "my.model:latest",
    "A" * 128,
    "gpt-4.1-2025-04-14",
    "anthropic/claude-3.5-sonnet:beta",
]
_MODEL_REFUSE_PATTERN = [
    "",
    "has space",
    "semi;colon",
    "dollar$sign",
    "new\nline",
    "tab\there",
    "back\\slash",
    "question?mark",
    "hash#tag",
    "at@sign",
    "paren(open",
]
# CAO's own constants, read from this repository so that a change in CAO fails this test.
_CAO_CONSTANTS = sup.ROOT.parents[2] / "src" / "cli_agent_orchestrator" / "constants.py"


def _cao_model_rule() -> tuple:
    text = _CAO_CONSTANTS.read_text("utf-8")
    pattern = re.search(r'^MODEL_ID_RE = r"([^"]+)"$', text, re.M)
    max_len = re.search(r"^MODEL_ID_MAX_LEN = (\d+)$", text, re.M)
    assert pattern and max_len, "CAO's MODEL_ID_RE or MODEL_ID_MAX_LEN moved; update this test"
    return pattern.group(1), int(max_len.group(1))


def test_model_pattern_matches_cao_regex() -> None:
    from cao_shelf.actions import MODEL_ID_PATTERN, START

    cao_pattern, cao_max_len = _cao_model_rule()
    assert START["model"].max_len == cao_max_len
    cao_re = re.compile(cao_pattern)
    shelf_re = re.compile(MODEL_ID_PATTERN)
    for sample in _MODEL_ACCEPT:
        assert cao_re.fullmatch(sample), f"CAO should accept {sample!r}"
        assert shelf_re.fullmatch(sample), f"shelf should accept {sample!r}"
    for sample in _MODEL_REFUSE_PATTERN:
        assert cao_re.fullmatch(sample) is None, f"CAO should refuse {sample!r}"
        assert shelf_re.fullmatch(sample) is None, f"shelf should refuse {sample!r}"


def test_cao_model_id_re_equals_anchored_shelf_pattern() -> None:
    """Direct string comparison: CAO's regex is `^` + shelf-core's pattern + `$`."""
    from cao_shelf.actions import MODEL_ID_PATTERN, START

    cao_pattern, cao_max_len = _cao_model_rule()
    assert cao_pattern == f"^{MODEL_ID_PATTERN}$"
    assert cao_max_len == START["model"].max_len


def test_start_schema_and_python_spec_agree_on_model() -> None:
    from cao_shelf.actions import MODEL_ID_PATTERN, START

    schema = sup.load(sup.SCHEMAS / "actions.schema.json")
    assert "model" in START, "Python START must have model"
    for name in ("StartRequest", "RelayStart"):
        prop = schema["$defs"][name]["properties"].get("model")
        assert prop is not None, f"schema {name} must have model"
        assert prop["type"] == ["string", "null"]
        assert prop["maxLength"] == START["model"].max_len
        assert prop["pattern"] == f"^{MODEL_ID_PATTERN}$"


def test_profiles_are_cached_for_a_minute(rig: ActionsRig) -> None:
    rig.actions.profiles()
    rig.now += 59
    rig.actions.profiles()
    assert rig.cao.count("GET", "/agents/profiles") == 1
    rig.now += 2
    assert rig.actions.profiles()["profiles"][0]["name"] == "developer"
    assert rig.cao.count("GET", "/agents/profiles") == 2


# ----------------------------------------------------------------------------- start error reasons
def _start_body(key: int = 100) -> Dict[str, Any]:
    return {
        "idempotency_key": f"{key:032x}",
        "agent_profile": "developer",
        "working_directory": "/work/project",
    }


def _start_body_with_provider(provider: str, key: int = 100) -> Dict[str, Any]:
    return {**_start_body(key), "provider": provider}


def _make_cao_fail(rig: ActionsRig, status: int, detail: str) -> None:
    """Replace the FakeCao POST /sessions handler to return an error."""
    real_route = rig.cao._route

    def failing_route(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "POST" and path == "/sessions":
            return status, {"detail": detail}
        return real_route(method, path, query, body)

    rig.cao._route = failing_route  # type: ignore[assignment]


def test_start_error_name_taken(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Session 'cao-my-project' already exists")
    e = err(rig.actions.start, _start_body())
    assert e.code == "cao_error"
    assert e.detail["reason"] == "name_taken"
    assert "already exists" in e.message
    assert "cao-my-project" not in e.message


def test_start_error_directory_does_not_exist(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Working directory does not exist: /nonexistent")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"
    assert "working directory" in e.message.lower()
    assert "/nonexistent" not in e.message


def test_start_error_directory_cannot_be_used(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Working directory '/etc/shadow' cannot be used: not allowed by policy",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"
    assert "/etc/shadow" not in e.message


def test_start_error_directory_must_be_absolute(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Working directory must be an absolute path, got 'relative/path'")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"


def test_start_error_directory_is_not_a_folder(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "'/tmp/file.txt' is not a folder")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"


def test_start_error_cannot_expand_home(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Cannot expand '~nobody/proj': no home directory for that user")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"


def test_start_error_unknown_provider(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Unknown provider type: imaginary_cli")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_invalid"
    assert "imaginary_cli" not in e.message


def test_start_error_kiro_agent_not_found(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro agent 'analysis_supervisor' was not found in any agent directory CAO searches",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "profile_missing"
    assert "analysis_supervisor" not in e.message


def test_start_error_kiro_identity_not_confirmed(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro agent identity not confirmed for 'analysis_supervisor': "
        "no TUI header row matching the expected agent was found after kiro-cli started",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "analysis_supervisor" not in e.message
    assert "kiro_cli" in e.message.lower() or "agent CLI" in e.message


def test_start_error_kiro_identity_with_explicit_provider(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro agent identity not confirmed for 'developer': no TUI header row found",
    )
    e = err(rig.actions.start, _start_body_with_provider("kiro_cli"))
    assert e.detail["reason"] == "provider_failed"
    assert "kiro_cli" in e.message


def test_start_error_kiro_started_wrong_agent(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro started agent 'other_agent' instead of 'developer'. "
        "Check that the agent profile is correctly installed.",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "other_agent" not in e.message


def test_start_error_fallback_for_unknown_detail(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 400, "Something entirely unexpected happened")
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "unknown"
    assert "name" in e.message.lower() and "directory" in e.message.lower()
    assert "Something entirely unexpected" not in e.message


def test_start_error_no_echo_of_request_values(rig: ActionsRig) -> None:
    """The error message must not contain the session name, path, or profile from the request."""
    _make_cao_fail(
        rig,
        400,
        "Session 'cao-secret-project-name' already exists",
    )
    body = {
        "idempotency_key": f"{200:032x}",
        "name": "secret-project-name",
        "agent_profile": "my-custom-profile",
        "working_directory": "/home/user/secret/path",
    }
    e = err(rig.actions.start, body)
    assert "secret-project-name" not in e.message
    assert "my-custom-profile" not in e.message
    assert "/home/user/secret/path" not in e.message


def test_start_error_body_size_cap(rig: ActionsRig) -> None:
    """A very large CAO body must not cause problems; the detail is capped."""
    _make_cao_fail(rig, 400, "x" * 50_000)
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "unknown"
    assert e.code == "cao_error"


def test_start_error_non_json_body(rig: ActionsRig) -> None:
    """A non-JSON response body must still classify as unknown."""
    import io

    real_open = rig.opener.open

    def raw_open(req: Any, timeout: Any = None) -> Any:
        import urllib.parse

        parts = urllib.parse.urlsplit(req.full_url)
        if req.get_method() == "POST" and parts.path == "/sessions":
            body = io.BytesIO(b"<html>Bad Gateway</html>")
            raise urllib.error.HTTPError(req.full_url, 502, "err", {}, body)  # type: ignore[arg-type]
        return real_open(req, timeout=timeout)

    rig.opener.open = raw_open  # type: ignore[assignment]
    e = err(rig.actions.start, _start_body())
    assert e.code == "cao_error"
    assert e.detail["reason"] == "unknown"


def test_start_error_cao_detail_not_in_envelope(rig: ActionsRig) -> None:
    """The cao_detail from the CAO body must not leak into the client-facing error envelope."""
    _make_cao_fail(
        rig,
        400,
        "Session 'cao-x' already exists",
    )
    e = err(rig.actions.start, _start_body())
    assert "cao_detail" not in (e.detail or {})
    assert "cao_status" in (e.detail or {})
    assert "reason" in (e.detail or {})


def test_start_error_preserves_cao_status(rig: ActionsRig) -> None:
    _make_cao_fail(rig, 422, "Validation error on the request")
    e = err(rig.actions.start, _start_body())
    assert e.detail["cao_status"] == 422


def test_start_error_confusing_path_already_exists(rig: ActionsRig) -> None:
    """A working-directory error whose path contains 'already exists' must not misclassify."""
    _make_cao_fail(
        rig,
        400,
        "Working directory '/tmp/already exists/proj' cannot be used: permission denied",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"
    assert "already exists" not in e.message.lower()


def test_start_error_confusing_path_identity_not_confirmed(rig: ActionsRig) -> None:
    """A working-directory error whose path contains 'identity not confirmed' stays directory_missing."""
    _make_cao_fail(
        rig,
        400,
        "Folder '/tmp/identity not confirmed' does not exist and could not be created: denied",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "directory_missing"
    assert "identity not confirmed" not in e.message


def test_start_error_known_provider_in_message(rig: ActionsRig) -> None:
    """A provider from _KNOWN_PROVIDERS is named in the error message."""
    _make_cao_fail(
        rig,
        400,
        "Kiro agent identity not confirmed for 'developer': no TUI header row found",
    )
    e = err(rig.actions.start, _start_body_with_provider("claude_code"))
    assert e.detail["reason"] == "provider_failed"
    assert "claude_code" in e.message


def test_start_error_unknown_provider_uses_generic_message(rig: ActionsRig) -> None:
    """A provider NOT in _KNOWN_PROVIDERS gets the provider-less message."""
    _make_cao_fail(
        rig,
        400,
        "Kiro agent identity not confirmed for 'developer': no TUI header row found",
    )
    e = err(rig.actions.start, _start_body_with_provider("custom_cli"))
    assert e.detail["reason"] == "provider_failed"
    assert "custom_cli" not in e.message
    assert "agent CLI" in e.message


def test_start_error_kiro_missing_cli(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro engine 'v2' cannot start because 'kiro-cli' was not found. "
        "Install Kiro CLI or select another provider.",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "v2" not in e.message
    assert "kiro-cli" not in e.message


def test_start_error_kiro_missing_cli_with_provider(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro engine 'v2' cannot start because 'kiro-cli' was not found. "
        "Install Kiro CLI or select another provider.",
    )
    e = err(rig.actions.start, _start_body_with_provider("kiro_cli"))
    assert e.detail["reason"] == "provider_failed"
    assert "kiro_cli" in e.message


def test_start_error_kiro_probe_timeout(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro capability probe for engine 'v2' timed out after 5.0s.",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "v2" not in e.message
    assert "5.0" not in e.message


def test_start_error_kiro_probe_timeout_with_provider(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro capability probe for engine 'v2' timed out after 5.0s.",
    )
    e = err(rig.actions.start, _start_body_with_provider("kiro_cli"))
    assert e.detail["reason"] == "provider_failed"
    assert "kiro_cli" in e.message


def test_start_error_kiro_probe_unusable(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro capability probe for engine 'v2' returned unusable help output.",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "v2" not in e.message
    assert "unusable" not in e.message


def test_start_error_kiro_probe_unusable_with_provider(rig: ActionsRig) -> None:
    _make_cao_fail(
        rig,
        400,
        "Kiro capability probe for engine 'v2' returned unusable help output.",
    )
    e = err(rig.actions.start, _start_body_with_provider("kiro_cli"))
    assert e.detail["reason"] == "provider_failed"
    assert "kiro_cli" in e.message


def test_start_error_kiro_probe_v3_engine(rig: ActionsRig) -> None:
    """The pattern matches any engine value, not just 'v2'."""
    _make_cao_fail(
        rig,
        400,
        "Kiro capability probe for engine 'v3' timed out after 10.0s.",
    )
    e = err(rig.actions.start, _start_body())
    assert e.detail["reason"] == "provider_failed"
    assert "v3" not in e.message
    assert "10.0" not in e.message


def test_known_providers_match_cao_provider_type() -> None:
    """_KNOWN_PROVIDERS must stay in step with CAO's ProviderType enum values."""
    from cao_shelf.actions import _KNOWN_PROVIDERS

    provider_py = sup.ROOT.parents[2] / "src" / "cli_agent_orchestrator" / "models" / "provider.py"
    text = provider_py.read_text("utf-8")
    values = set(re.findall(r'= "([^"]+)"', text))
    assert values, "could not parse ProviderType values; has the file moved?"
    assert _KNOWN_PROVIDERS == values
