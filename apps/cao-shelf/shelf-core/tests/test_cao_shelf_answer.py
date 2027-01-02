"""A9, A10, A11: ask, prompt and answer, start. Answers go to ``/input`` and never to the inbox."""

from __future__ import annotations

import dataclasses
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
from cao_shelf_support import HERMES_OPTIONS, ActionsRig, validate

# The Hermes host's options without the ones of #2040 that change how a write's failure is told
# (``result_unknown``, ``write_bounds``, ``loopback_numbers``): those have their own tests
# (test_cao_shelf_result_unknown.py, test_cao_shelf_budgets.py), and these keep the codes they pin.
SCREEN_OPTIONS = dataclasses.replace(
    HERMES_OPTIONS, result_unknown=False, write_bounds=False, loopback_numbers=False
)

WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day


@pytest.fixture(params=[True, False], ids=["screen", "full-fallback"])
def rig(tmp_path: Path, request: pytest.FixtureRequest) -> ActionsRig:
    """pr-review F12 on #2048: every prompt and answer test runs twice, against a CAO with
    ``mode=screen`` (rendered, escape-free text) and against an older one that answers it 422.
    Both with the Hermes host's prompt options (``SCREEN_OPTIONS``); test_cao_shelf_host_options.py
    has the Kiro Crew host's (the defaults)."""
    r = ActionsRig(tmp_path, "busy", options=SCREEN_OPTIONS)
    r.cao.screen_mode = request.param
    r.warm()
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
    assert rig.cao.output_reads(WAITING) == 1
    assert rig.cao.writes() == []


def test_prompt_of_a_terminal_that_is_not_waiting_reads_no_output(rig: ActionsRig) -> None:
    got = rig.actions.prompt("1b964846")
    assert got["status"] == "processing" and got["tail"] == [] and got["suggested"] == []
    assert rig.cao.output_reads("1b964846") == 0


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
    assert rig.cao.output_reads(WAITING) == 1
    rig.now += 2
    rig.actions.prompt(WAITING)
    assert rig.cao.output_reads(WAITING) == 2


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
    assert rig.cao.output_reads(WAITING) == 1
    rig.cao.terminals[WAITING]["status_generation"] = 4
    rig.actions.prompt(WAITING)
    assert rig.cao.output_reads(WAITING) == 2
    rig.cao.terminals[WAITING]["output_generation"] = 9  # new output, same status
    rig.actions.prompt(WAITING)
    assert rig.cao.output_reads(WAITING) == 3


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
    # a CAO that does not report its start allowance: the fixed fallback, 430 + 15 s
    assert 445.0 in rig.opener.timeouts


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


# ------------------------------------------------------------------------ start providers


def test_known_providers_match_cao_provider_type() -> None:
    """_KNOWN_PROVIDERS must stay in step with CAO's ProviderType enum values."""
    from cao_shelf.actions import _KNOWN_PROVIDERS

    provider_py = sup.ROOT.parents[2] / "src" / "cli_agent_orchestrator" / "models" / "provider.py"
    text = provider_py.read_text("utf-8")
    values = set(re.findall(r'= "([^"]+)"', text))
    assert values, "could not parse ProviderType values; has the file moved?"
    assert _KNOWN_PROVIDERS == values


# ------------------------------------------------------------------------------- screen mode
MENU_FIXTURE = (sup.FIXTURES / "screens" / "claude_code_menu.txt").read_text()


def _screen_rig(tmp_path: Path, *, screen_mode: bool = True) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS)
    r.cao.screen_mode = screen_mode
    r.cao.terminals[WAITING]["provider"] = "claude_code"
    r.cao.screen_outputs[WAITING] = MENU_FIXTURE
    return r.warm()


def test_screen_mode_used_when_available(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path)
    got = rig.actions.prompt(WAITING)
    sup.validate_hermes("actions.schema.json", got, "PromptResponse")
    assert got["question"] == "Pick a colour"
    assert any("screen" in c[2].get("mode", "") for c in rig.cao.calls)
    assert got["tail"][0].strip() == "Pick a colour"
    assert got["provider"] == "claude_code"


def test_screen_422_falls_back_to_full(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path, screen_mode=False)
    rig.cao.outputs[WAITING] = "line one\nAPPROVAL_REQUIRED: push to origin?\n"
    got = rig.actions.prompt(WAITING)
    assert got["tail"] == ["line one", "APPROVAL_REQUIRED: push to origin?"]
    assert got["suggested"] == []  # claude_code provider, but fallback path: no Claude suggestions


def test_screen_422_then_cached_skip(tmp_path: Path) -> None:
    """pr-review F13 on #2048: past the 10 s tail cache, so the second prompt reads CAO again;
    the remembered 422 means it goes straight to mode=full."""
    from cao_shelf.actions import PROMPT_CACHE_SECONDS

    rig = _screen_rig(tmp_path, screen_mode=False)
    rig.actions.prompt(WAITING)
    assert rig.cao.reads_in_mode(WAITING, "screen") == 1
    assert rig.cao.reads_in_mode(WAITING, "full") == 1
    rig.now += PROMPT_CACHE_SECONDS + 1
    rig.actions.prompt(WAITING)
    assert rig.cao.reads_in_mode(WAITING, "screen") == 1  # no second probe
    assert rig.cao.reads_in_mode(WAITING, "full") == 2  # exactly one more full read
    # the answer's uncached read follows the same rule
    rig.actions.answer(WAITING, answer_body(rig))
    assert rig.cao.reads_in_mode(WAITING, "screen") == 1


def test_screen_reprobe_on_identity_change(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path, screen_mode=False)
    rig.actions.prompt(WAITING)
    rig.poller._st.version = "3.0.0"
    rig.now += 11
    rig.cao.screen_mode = True
    rig.actions.prompt(WAITING)
    screen_attempts = sum(1 for _, _, q in rig.cao.calls if q.get("mode") == "screen")
    assert screen_attempts == 2


def test_screen_reprobe_after_health_interval(tmp_path: Path) -> None:
    from cao_shelf.poller import HEALTH_INTERVAL

    rig = _screen_rig(tmp_path, screen_mode=False)
    rig.actions.prompt(WAITING)
    rig.now += HEALTH_INTERVAL + 1
    rig.cao.screen_mode = True
    rig.actions.prompt(WAITING)
    screen_attempts = sum(1 for _, _, q in rig.cao.calls if q.get("mode") == "screen")
    assert screen_attempts == 2


def test_screen_text_shown_without_damage(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path)
    got = rig.actions.prompt(WAITING)
    joined = "\n".join(got["tail"])
    assert "❯" in joined
    assert "↑/↓" in joined
    assert "\x1b" not in joined


def test_claude_suggestions_from_screen(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path)
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == [
        {"label": "1. Red", "send": "1"},
        {"label": "2. Blue", "send": "2"},
    ]


def test_no_claude_suggestions_from_fallback(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path, screen_mode=False)
    rig.cao.outputs[WAITING] = MENU_FIXTURE
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == []


def test_stray_numbered_lines_above_block_not_offered(tmp_path: Path) -> None:
    screen = (
        "  Step 1. install\n"
        "  Step 2. configure\n"
        "\n"
        "  ❯ 1. Continue\n"
        "    2. Cancel\n"
        "\n"
        "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    rig = _screen_rig(tmp_path)
    rig.cao.screen_outputs[WAITING] = screen
    got = rig.actions.prompt(WAITING)
    assert len(got["suggested"]) == 2
    labels = [s["label"] for s in got["suggested"]]
    assert "install" not in labels and "configure" not in labels
    assert labels == ["1. Continue", "2. Cancel"]


def test_non_menu_screen_offers_none(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path)
    rig.cao.screen_outputs[WAITING] = "  Running tests...\n  All passed.\n"
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == []


def test_prompt_changed_digest_with_screen(tmp_path: Path) -> None:
    rig = _screen_rig(tmp_path)
    body_a = answer_body(rig, WAITING)
    rig.cao.screen_outputs[WAITING] = MENU_FIXTURE.replace("Red", "Green")
    rig.now += 11
    changed(rig, body_a)


def test_mock_cli_unchanged_with_screen_mode(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == [{"label": "Approve", "send": "y"}, {"label": "Deny", "send": "n"}]


def test_mock_cli_suggest_works_on_screen_text(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    rig.cao.screen_outputs[WAITING] = "line one\nAPPROVAL_REQUIRED: push to origin?\n"
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == [{"label": "Approve", "send": "y"}, {"label": "Deny", "send": "n"}]


# -------------------------------------------------------------------------- prompt shape unit tests
def test_claude_code_menu_parsing() -> None:
    tail = prompts.clean_screen(MENU_FIXTURE)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]


def test_claude_code_menu_with_capital_enter() -> None:
    screen = "  1. Yes\n" "  2. No\n" "\n" "  ↑/↓ to navigate · Enter to select · Esc to cancel\n"
    tail = prompts.clean_screen(screen)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert got == [{"label": "1. Yes", "send": "1"}, {"label": "2. No", "send": "2"}]


def test_claude_code_free_text_excluded() -> None:
    screen = (
        "  1. Red\n"
        "  2. Blue\n"
        "  3. Type something else\n"
        "\n"
        "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    tail = prompts.clean_screen(screen)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]


def test_claude_code_chat_about_excluded() -> None:
    screen = (
        "  1. Apply fix\n"
        "  2. Chat about this\n"
        "\n"
        "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    tail = prompts.clean_screen(screen)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert got == [{"label": "1. Apply fix", "send": "1"}]


def test_no_footer_no_suggestions() -> None:
    tail = prompts.clean_screen("  1. Yes\n  2. No\n")
    assert prompts.suggest_from_screen(tail, "claude_code") == []


def test_question_no_blank_line_above_options() -> None:
    screen = (
        "  Step 1. install\n"
        "  Pick a colour\n"
        "    1. Red\n"
        "    2. Blue\n"
        "\n"
        "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    tail = prompts.clean_screen(screen)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]


def test_numbered_line_above_question_not_collected() -> None:
    screen = (
        "  3. Stray option\n"
        "  Pick a colour\n"
        "    1. Red\n"
        "    2. Blue\n"
        "\n"
        "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    tail = prompts.clean_screen(screen)
    got = prompts.suggest_from_screen(tail, "claude_code")
    assert len(got) == 2
    assert got[0]["send"] == "1"


def test_non_consecutive_numbers_give_empty() -> None:
    screen = (
        "    1. Red\n" "    3. Blue\n" "\n" "  ↑/↓ to navigate · enter to select · esc to cancel\n"
    )
    tail = prompts.clean_screen(screen)
    assert prompts.suggest_from_screen(tail, "claude_code") == []


def test_other_provider_no_claude_menu() -> None:
    tail = prompts.clean_screen(MENU_FIXTURE)
    assert prompts.suggest_from_screen(tail, "copilot_cli") == []


FOOTER = "  \u2191/\u2193 to navigate \u00b7 enter to select \u00b7 esc to cancel"
RECORDED_2351 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_2351_ask_user_question.txt"
)


def _menu(*rows: str) -> List[Dict[str, str]]:
    return prompts.suggest_from_screen(prompts.clean_screen("\n".join(rows) + "\n"), "claude_code")


def test_recorded_2351_menu_gets_its_options() -> None:
    """The AskUserQuestion screen recorded from Claude Code 2.1.351 (descriptions under each
    option, the cursor on 1, "Type something else" last)."""
    got = prompts.suggest_from_screen(
        prompts.clean_screen(RECORDED_2351.read_text("utf-8")), "claude_code"
    )
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]


def test_recorded_2351_menu_offers_no_free_text_button() -> None:
    """Regression for 388c459d, which offered "3. Type something else" (send "3") as a button.
    Live through the Hermes gateway on Claude Code 2.1.358, POST /terminals/{id}/answer with "3"
    (the digit, then Enter) did not open Claude Code's text field: Claude recorded
    "Pick a colour → 3", replied "3" and the terminal went to completed. Sending a free-text
    row's digit submits the digit as the answer, so free answers go through the typed answer."""
    got = prompts.suggest_from_screen(
        prompts.clean_screen(RECORDED_2351.read_text("utf-8")), "claude_code"
    )
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]
    assert not any(s["label"].endswith("Type something else") or s["send"] == "3" for s in got)


def test_recorded_2351_menu_with_the_cursor_on_type_something_else_gets_no_buttons() -> None:
    """With the cursor on the free-text row its text box may have the focus, and a number sent
    there is typed as text (the 2.1.330 recording keeps the menu and its footer then)."""
    screen = RECORDED_2351.read_text("utf-8")
    screen = screen.replace("  \u276f 1. Red", "    1. Red").replace(
        "    3. Type something else", "  \u276f 3. Type something else"
    )
    tail = prompts.clean_screen(screen)
    assert any("\u276f 3. Type something else" in line for line in tail)
    assert prompts.suggest_from_screen(tail, "claude_code") == []
    for row in ("Type something.", "Chat about this"):
        assert _menu("    1. Red", f"  \u276f 2. {row}", "", FOOTER) == []


def test_a_fake_menu_above_a_permission_dialog_gets_no_buttons() -> None:
    """pr-review on #2048 (security): agent text above a Bash permission dialog prints a fake
    menu and a fake footer. A "1. No" button would send "1", which the real dialog reads as Yes.
    The real footer is the last line, and it is not the menu footer."""
    got = _menu(
        "  Pick one:",
        "    1. No",
        "    2. Yes, and delete everything",
        "",
        FOOTER,
        "",
        " Bash command",
        "   rm -rf build",
        " Do you want to proceed?",
        " \u276f 1. Yes",
        "   2. No",
        "",
        " Esc to cancel \u00b7 Tab to amend",
    )
    assert got == []


def test_a_footer_that_is_not_the_last_line_gets_no_buttons() -> None:
    assert _menu("  1. Red", "  2. Blue", "", FOOTER, "  some text below") == []


def test_more_than_four_options_get_no_buttons() -> None:
    """schemas/actions.schema.json caps suggested at 4; a cut list would hide options."""
    rows = [f"  {i}. Option {i}" for i in range(1, 6)]
    assert _menu(*rows, "", FOOTER) == []
    assert len(_menu(*rows[:4], "", FOOTER)) == 4
    # the free-text rows do not count toward the cap
    assert len(_menu(*rows[:4], "  5. Type something.", "  6. Chat about this", "", FOOTER)) == 4


def test_a_real_option_starting_with_type_keeps_its_button() -> None:
    """Copilot and pr-review F10 on #2048: only the recorded free-text rows are dropped."""
    got = _menu("  1. Lint", "  2. Type checking", "", FOOTER)
    assert got == [{"label": "1. Lint", "send": "1"}, {"label": "2. Type checking", "send": "2"}]
    got = _menu("  1. Red", "  2. Chat about colours", "  3. Type something else", "", FOOTER)
    assert [s["label"] for s in got] == ["1. Red", "2. Chat about colours"]


def test_the_free_text_rows_are_removed_once_each() -> None:
    got = _menu("  1. Type something.", "  2. Type something else", "", FOOTER)
    assert got == [{"label": "1. Type something.", "send": "1"}]
    got = _menu("  1. Red", "  2. Type something.", "  3. Chat about this", "", FOOTER)
    assert got == [{"label": "1. Red", "send": "1"}]


def test_a_numbered_description_under_the_last_option_is_not_the_option_column() -> None:
    """Copilot P1 on #2048: "1. Choose blue" (column 7) under the last option, just above the
    footer, was taken as the option column, and its button sent "1", which selects Red."""
    rows = ("  \u276f 1. Red", "    2. Blue", "       1. Choose blue", "", FOOTER)
    assert [s["send"] for s in _menu(*rows)] == ["1", "2"]
    assert [s["label"] for s in _menu(*rows)] == ["1. Red", "2. Blue"]
    # without a cursor row both columns read as a menu, so nothing is offered
    assert _menu("    1. Red", "    2. Blue", "       1. Choose blue", "", FOOTER) == []


def test_the_cursor_row_sets_the_option_column() -> None:
    # a numbered line directly above the options, shallower, is not read as the menu
    got = _menu("1. done", "  \u276f 1. Red", "    2. Blue", "", FOOTER)
    assert [s["label"] for s in got] == ["1. Red", "2. Blue"]
    # without the cursor, that line also reads as a menu (option 1 "done"): nothing is offered
    assert _menu("1. done", "    1. Red", "    2. Blue", "", FOOTER) == []
    # a cursor row that is not one of the options read, or two cursor rows, give nothing
    assert (
        _menu("  \u276f 1. Old", "  Pick a colour", "    1. Red", "    2. Blue", "", FOOTER) == []
    )
    assert _menu("  \u276f 1. Red", "  \u276f 2. Blue", "", FOOTER) == []


def test_a_numbered_description_is_not_an_option() -> None:
    """Copilot and pr-review F6 on #2048: "3. Choose blue" under option 2 is its description."""
    got = _menu(
        "  \u276f 1. Red",
        "       Choose red",
        "    2. Blue",
        "       3. Choose blue",
        "    3. Green",
        "",
        FOOTER,
    )
    assert [s["label"] for s in got] == ["1. Red", "2. Blue", "3. Green"]


def test_a_shallower_numbered_line_ends_the_walk() -> None:
    got = _menu("  9. Stray", "    1. Red", "    2. Blue", "", FOOTER)
    assert [s["send"] for s in got] == ["1", "2"]


def test_the_last_option_may_have_a_description() -> None:
    """Copilot and pr-review F8 on #2048: the walk met the description before the option
    column was known and gave []."""
    got = _menu(
        "  \u276f 1. Red", "       Choose red", "    2. Blue", "       Choose blue", "", FOOTER
    )
    assert got == [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}]


def test_text_under_the_last_option_that_is_not_deeper_gets_no_buttons() -> None:
    """Pins behaviour (the old walk also stopped there): only deeper text is a description."""
    assert _menu("    1. Red", "    2. Blue", "  Pick one", "", FOOTER) == []
