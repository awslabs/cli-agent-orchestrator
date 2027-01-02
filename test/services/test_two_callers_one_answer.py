"""Everyone who waits for a terminal gets the answer to their own question (#1936).

Questions queue in the inbox of a busy terminal S and are typed one at a time.
S answers each in plain text, so CAO reads the answer from the screen, and has
to read it before it types the next question. The real delivery, edge rules,
completion check, database, status monitor and event consumers run here. Only
the pane is simulated: a test says when S shows work and what is on its screen.
"""

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from test.services.test_restart_waits import _fails_once
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import status_monitor as monitor_module
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.inbox_service import InboxService
from cli_agent_orchestrator.services.status_monitor import StatusMonitor

C, S, X, Y, W = "cccc0001", "55550002", "aaaa0003", "bbbb0004", "dddd0005"
MAYBE = "may belong to another question"


@pytest.fixture
def pane(isolated_memory_db, monkeypatch):
    """S is at the prompt after an earlier turn. ``typed`` lists what each terminal was sent."""
    for terminal, caller in ((C, None), (S, C), (X, None), (Y, None), (W, S)):
        db.create_terminal(terminal, "s", terminal, "claude_code", "developer", caller_id=caller)
    monitor, screen, typed = StatusMonitor(), {S: "an old answer", W: "an old answer"}, []
    no_provider = MagicMock()
    no_provider.get_provider.return_value = None
    monkeypatch.setattr(monitor_module, "provider_manager", no_provider)
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
    monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRMATION", False)
    box = InboxService()
    for module in (svc, inbox_module):
        monkeypatch.setattr(module, "status_monitor", monitor)
        monkeypatch.setattr(module, "inbox_service", box)
    monkeypatch.setattr(svc, "_deliver", lambda *_a: None)

    def output(terminal, status):
        with monitor._lock:
            for count in (monitor._capture_generation, monitor._output_generation):
                count[terminal] = count.get(terminal, 0) + 1
        monitor._apply_detection(terminal, status)

    def dispatch_input(terminal, text, **_):
        typed.append((terminal, text))
        monitor.notify_input_sent(terminal)
        return monitor.output_generation(terminal)

    terminals = MagicMock()
    terminals.dispatch_input.side_effect = dispatch_input
    terminals.get_output.side_effect = lambda terminal, _mode: screen[terminal]
    for module in (svc, inbox_module):
        monkeypatch.setattr(module, "terminal_service", terminals)

    def works(terminal=S):
        output(terminal, TerminalStatus.PROCESSING)

    def answers(text, terminal=S):
        """The turn ends with ``text`` on the screen."""
        works(terminal)
        screen[terminal] = text
        output(terminal, TerminalStatus.COMPLETED)

    monitor.notify_input_sent(S)
    answers("an old answer")
    return SimpleNamespace(typed=typed, works=works, answers=answers, box=box, monitor=monitor)


def _ask(sender, text, receiver=S, expect_reply=True):
    """What the inbox POST stores before it tries to deliver."""
    message = db.create_inbox_message(sender, receiver, text)
    svc.on_send_message(sender, receiver, message.id, expect_reply=expect_reply)
    return message.id


def _received(terminal):
    return [m.message for m in db.get_inbox_messages(terminal, limit=50)]


def _answers_to(terminal):
    return [text.split("---\n")[-1] for text in _received(terminal)]


def _deliver_then_check(pane):
    pane.box.deliver_pending(S)
    svc.evaluate_completion(S)


def _check_then_deliver(pane):
    svc.evaluate_completion(S)
    pane.box.deliver_pending(S)


ORDERS = pytest.mark.parametrize("idle", [_deliver_then_check, _check_then_deliver])


@pytest.mark.parametrize("sender, question", [(X, False), (C, True)])
def test_eager_delivery_preserves_open_answer(pane, monkeypatch, sender, question):
    """Neither another caller nor a new question may take over the current answer."""
    monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", True)
    _ask(C, "first")
    # Queue both before the first delivery so a second question opens its own wait.
    _ask(sender, "next", expect_reply=question)
    assert pane.box.deliver_pending(S) == 1
    pane.works()
    assert pane.box.deliver_pending(S) == inbox_module.DELIVERY_DEFERRED
    assert pane.typed == [(S, "first")]


@ORDERS
@pytest.mark.parametrize("callers", [(C, X), (X, C), (C, X, Y), (C, C), (X, X, C)])
def test_each_question_gets_its_own_answer(pane, idle, callers):
    questions = [f"question {n}" for n, _ in enumerate(callers)]
    for caller, question in zip(callers, questions):
        _ask(caller, question)
    idle(pane)
    for question in questions:
        assert pane.typed[-1] == (S, question)
        pane.answers(f"answer to {question}")
        idle(pane)
    assert pane.typed == [(S, question) for question in questions]
    for caller in set(callers):
        assert _answers_to(caller) == [
            f"answer to {q}" for who, q in zip(callers, questions) if who == caller
        ]
        assert not any(MAYBE in text for text in _received(caller))
    assert db.list_open_edges_into(S) == []


@ORDERS
def test_late_questions_get_their_own_answers_too(pane, idle, monkeypatch):
    """Typed with a note that says when it was sent (#1904), a question still ends the turn before it."""
    an_hour_on = datetime.now(timezone.utc) + timedelta(hours=1, seconds=30)
    monkeypatch.setattr(inbox_module, "_utc_now", lambda: an_hour_on)
    dispatched = inbox_module.terminal_service.dispatch_input
    for caller, question in ((C, "question 0"), (X, "question 1")):
        _ask(caller, question)
    idle(pane)
    for n in (0, 1):
        assert pane.typed[-1] == (S, f"question {n}")
        typed = dispatched.call_args.kwargs["typed_text"]
        assert typed.startswith("[Late message: sent ")
        assert typed.endswith(f" UTC, 1 h 0 min ago] question {n}")
        pane.answers(f"answer {n}")
        idle(pane)
    assert (_answers_to(C), _answers_to(X)) == (["answer 0"], ["answer 1"])
    assert not any(MAYBE in text for text in _received(C) + _received(X))


@ORDERS
@pytest.mark.parametrize("asked", [1, 2])
def test_a_later_question_that_shares_a_wait_is_answered_too(pane, idle, asked):
    """X asks again while it waits already. That opens no second wait, until the first one ends."""
    _ask(X, "first question from X")
    idle(pane)
    pane.works()
    _ask(Y, "question from Y")
    for n in range(asked):
        _ask(X, f"later question {n} from X")
    db.create_inbox_message(X, S, "[CAO worker ended] ...", is_system_notice=True)
    assert len(db.list_open_edges_into(S)) == 2
    for text in ("first for X", "for Y", *(f"later {n} for X" for n in range(asked))):
        pane.answers(text)
        idle(pane)
    pane.answers("noted")
    idle(pane)
    assert _answers_to(Y) == ["for Y"]
    assert _answers_to(X)[0] == "first for X"
    assert len(_answers_to(X)) == 2  # as before, messages that share a wait share its notice
    assert db.list_open_edges_into(S) == []


@pytest.mark.parametrize("first", ["delivery", "check"])
def test_the_order_of_the_two_consumers_does_not_matter(pane, monkeypatch, first):
    """The server's own event consumers, with each of them held until the other is done."""
    typed_x, checked = threading.Event(), threading.Event()
    check, deliver = svc.evaluate_completion, pane.box.deliver_pending
    asked = {"done": False}

    def slow_check(*args, **kwargs):
        if asked["done"] and first == "delivery" and not kwargs:  # the consumer's own call
            assert typed_x.wait(10)
        try:
            return check(*args, **kwargs)
        finally:
            if asked["done"] and not kwargs:
                checked.set()

    def slow_deliver(*args, **kwargs):
        if asked["done"] and first == "check":
            assert checked.wait(10)
        try:
            return deliver(*args, **kwargs)
        finally:
            if (S, "question from X") in pane.typed:
                typed_x.set()

    monkeypatch.setattr(svc, "evaluate_completion", slow_check)
    monkeypatch.setattr(pane.box, "deliver_pending", slow_deliver)
    _ask(C, "question from C")
    _ask(X, "question from X")
    deliver(S)
    asked["done"] = True

    async def until(condition):
        for _ in range(500):
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the server did not get there")

    async def server():
        bus.set_loop(asyncio.get_running_loop())
        consumers = [asyncio.create_task(pane.box.run()), asyncio.create_task(svc.run())]
        try:
            await asyncio.sleep(0.05)
            pane.answers("answer for C")
            await until(lambda: pane.typed[-1] == (S, "question from X") and checked.is_set())
            pane.answers("answer for X")
            # A check that met a delivery attempt gives up, and the regular sweep repeats it.
            await until(lambda: svc.sweep() or _received(X))
        finally:
            for task in consumers:
                task.cancel()
            await asyncio.gather(*consumers, return_exceptions=True)
            bus.set_loop(None)

    asyncio.run(server())
    assert _answers_to(C) == ["answer for C"]
    assert _answers_to(X) == ["answer for X"]


@ORDERS
def test_answers_sent_as_messages_are_left_alone(pane, idle):
    _ask(C, "question from C")
    _ask(X, "question from X")
    idle(pane)
    _ask(S, "sent to C", receiver=C, expect_reply=False)
    pane.answers("I told C.")
    idle(pane)
    assert pane.typed == [(S, "question from C"), (S, "question from X")]
    assert _received(C) == ["sent to C"]
    pane.answers("answer for X")
    idle(pane)
    (text,) = _received(X)  # C's answer was sent, so this one can only be for X
    assert text.endswith("---\nanswer for X") and MAYBE not in text
    assert _received(C) == ["sent to C"]


@ORDERS
def test_a_message_without_a_wait_is_typed_as_before(pane, idle, monkeypatch):
    _ask(C, "question from C")
    idle(pane)
    _ask(X, "just so you know", expect_reply=False)
    pane.answers("answer for C")
    checks = MagicMock(wraps=svc.evaluate_completion)
    with monkeypatch.context() as patch:
        patch.setattr(svc, "evaluate_completion", checks)
        idle(pane)
    assert not [call for call in checks.call_args_list if "delivery_lock_held" in call.kwargs]
    assert pane.typed[-1] == (S, "just so you know")
    assert _received(C) == []
    pane.answers("noted")
    idle(pane)
    (text,) = _received(C)
    assert text.endswith("---\nnoted") and MAYBE not in text


@ORDERS
def test_nobody_waiting_means_no_check(pane, idle, monkeypatch):
    monkeypatch.setattr(svc, "_last_response", MagicMock(side_effect=AssertionError("not read")))
    _ask(C, "question from C")
    idle(pane)
    assert pane.typed == [(S, "question from C")]


@ORDERS
def test_a_terminal_that_waits_itself_gets_the_question_and_both_callers_the_notice(pane, idle):
    """S asked W something for C. W may need an answer from S first, so nothing is held back."""
    _ask(C, "question from C")
    idle(pane)
    _ask(S, "please check", receiver=W)
    pane.answers("I am waiting for W.")
    _ask(X, "question from X")
    idle(pane)
    assert pane.typed[-1] == (S, "question from X")
    assert _received(C) == []

    pane.answers("answer for X")
    db.close_open_edges_for_terminal(W, svc.EdgeState.WORKER_ENDED)
    idle(pane)
    for caller in (C, X):
        (text,) = _received(caller)
        assert MAYBE in text and text.endswith("---\nanswer for X")


@pytest.mark.parametrize("answered", [C, X])
@pytest.mark.parametrize("arrived", [True, False])
def test_one_of_two_mixed_questions_was_answered_by_message(pane, answered, arrived):
    """Both were typed before S answered, so what S says at the end can be about either."""
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    _ask(S, "please check", receiver=W)
    pane.answers("I am waiting for W.")
    _ask(X, "question from X")
    pane.box.deliver_pending(S)
    pane.works()
    reply = _ask(S, "sent", receiver=answered, expect_reply=False)
    if arrived:
        db.update_message_status(reply, MessageStatus.DELIVERED)
        db.close_edges_replied_by([reply])
    db.close_open_edges_for_terminal(W, svc.EdgeState.WORKER_ENDED)
    pane.answers("some last words")
    svc.evaluate_completion(S)
    (text,) = _received(X if answered == C else C)
    assert MAYBE in text
    assert _received(answered) == ["sent"]


@pytest.mark.parametrize("answered_c", [True, False])
def test_a_report_for_an_earlier_question_is_not_passed_off_as_the_answer(pane, answered_c):
    """S told C something and still waits for W about it, when X's question is typed."""
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    _ask(S, "please check", receiver=W)
    if answered_c:
        reply = _ask(S, "W is on it", receiver=C, expect_reply=False)
        db.update_message_status(reply, MessageStatus.DELIVERED)
        db.close_edges_replied_by([reply])
    pane.answers("I am waiting for W.")
    if answered_c:
        _ask(X, "question from X")
        pane.box.deliver_pending(S)
        pane.works()
    report = _ask(W, "all good", receiver=S, expect_reply=False)
    pane.answers("answer for X" if answered_c else "the plan")
    pane.box.deliver_pending(S)
    assert db.get_inbox_message(report).status == MessageStatus.DELIVERED
    pane.answers("W says all is good.")
    svc.evaluate_completion(S)
    (text,) = _received(X if answered_c else C)
    assert text.endswith("---\nW says all is good.")
    assert (
        MAYBE in text
    ) == answered_c  # C asked before S asked W: the report is about C's question


def test_what_another_terminal_is_asked_does_not_matter(pane):
    pane.monitor.notify_input_sent(W)
    pane.answers("an old answer", W)
    _ask(X, "question from X", receiver=W)
    assert pane.box.deliver_pending(W) == 1
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    pane.answers("answer for C")
    svc.evaluate_completion(S)
    (text,) = _received(C)
    assert MAYBE not in text


@ORDERS
def test_a_question_typed_before_the_last_one_showed_work_is_not_told_apart(
    pane, idle, monkeypatch
):
    _ask(C, "question from C")
    idle(pane)
    _ask(X, "question from X")
    # The wait for S to start on the first question is over (#1495).
    monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRM_TIMEOUT", 0)
    idle(pane)  # S still shows the old prompt
    assert [text for _, text in pane.typed] == ["question from C", "question from X"]
    assert _received(C) == []
    pane.answers("one answer to both")
    idle(pane)
    for caller in (C, X):
        (text,) = _received(caller)
        assert MAYBE in text and text.endswith("---\none answer to both")


@ORDERS
@pytest.mark.parametrize("path", ["confirmation off", "herdr TUI"])
def test_another_attempt_before_work_shows_mixes_no_answers(pane, idle, monkeypatch, path):
    """No submit confirmation runs here, so S can be tried again before it starts (#1495)."""
    if path == "herdr TUI":
        monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRMATION", True)
        inbox_module.get_backend().supports_event_inbox.return_value = True
        inbox_module.get_backend().event_inbox_confirms_submit.return_value = False
    _ask(C, "question from C")
    _ask(X, "question from X")
    for caller in (C, X):
        idle(pane)
        idle(pane)  # S still shows the old prompt
        pane.monitor.note_native_activity(S)  # how herdr reports work; not read on tmux
        pane.answers(f"answer for {caller}")
    idle(pane)
    assert [text for _, text in pane.typed] == ["question from C", "question from X"]
    for caller in (C, X):
        (text,) = _received(caller)
        assert text.endswith(f"---\nanswer for {caller}") and MAYBE not in text


@pytest.fixture
def together(pane, monkeypatch):
    """S's CLI and backend can take several messages in one turn (#1904)."""
    monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRMATION", True)
    monkeypatch.setattr(inbox_module, "INBOX_BATCH_MIN_AGE_SECONDS", 0)
    monkeypatch.setattr(InboxService, "_confirm_submitted", lambda *_a, **_k: True)
    monkeypatch.setattr(inbox_module, "provider_manager", MagicMock())
    inbox_module.provider_manager.get_provider.return_value.batches_inbox_messages = True
    inbox_module.get_backend().batches_inbox_messages.return_value = True
    inbox_module.terminal_service.input_box_is_empty.return_value = True


@ORDERS
def test_two_questions_are_not_typed_together(pane, idle, together):
    _ask(C, "question from C")
    _ask(X, "question from X")
    for caller in (C, X):
        idle(pane)
        pane.answers(f"answer for {caller}")
    idle(pane)
    assert [text for _, text in pane.typed] == ["question from C", "question from X"]
    for caller in (C, X):
        (text,) = _received(caller)
        assert text.endswith(f"---\nanswer for {caller}") and MAYBE not in text


def test_a_queued_notice_is_not_a_question(pane):
    """CAO names C as the sender when it tells S that C never got a message. C waits for nothing more."""
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    _ask(X, "question from X")
    db.create_inbox_message(C, S, "[CAO delivery failed] ...", is_system_notice=True)
    pane.answers("answer for C")
    pane.box.deliver_pending(S)
    assert _answers_to(C) == ["answer for C"]
    assert [edge.caller_id for edge in db.list_open_edges_into(S)] == [X]


@pytest.mark.parametrize("closed_by", ["message", "check"])
def test_an_earlier_question_that_is_settled_does_not_make_the_next_one_uncertain(pane, closed_by):
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    if closed_by == "message":
        reply = _ask(S, "sent to C", receiver=C, expect_reply=False)
        db.update_message_status(reply, MessageStatus.DELIVERED)
        db.close_edges_replied_by([reply])
    pane.answers("answer for C")
    svc.evaluate_completion(S)
    _ask(X, "question from X")
    pane.box.deliver_pending(S)
    pane.answers("answer for X")
    svc.evaluate_completion(S)
    (text,) = _received(X)
    assert MAYBE not in text


@pytest.mark.parametrize(
    "other",
    [None, "question", "plain message", "failed", "to S", "question later", "plain message later"],
)
def test_a_wait_that_starts_late_says_if_the_worker_did_something_else_since(pane, other):
    """W finished its task before S's wait opened. The server stopped there; its next start starts the wait."""
    db.update_terminal_initial_delivery(W, {"state": "delivered"}, only_if_pending=False)
    pane.monitor.notify_input_sent(W)
    pane.answers("answer to the task", W)
    if other and "later" not in other:
        receiver = S if other == "to S" else W
        sent = _ask(X, "something else", receiver=receiver, expect_reply=other == "question")
        if other == "failed":
            db.update_message_status(sent, MessageStatus.FAILED)
        elif other == "to S":
            db.update_message_status(sent, MessageStatus.DELIVERED)
        else:
            pane.box.deliver_pending(W)
            pane.answers("answer for X", W)
            svc.evaluate_completion(W)
    db.create_delegation_edge(S, W, EdgeSource.ASSIGN)
    svc.recover_waits_after_restart()
    if other and "later" in other:
        _ask(X, "something else", receiver=W, expect_reply=other == "question later")
        assert pane.box.deliver_pending(W) == 1
        pane.answers("answer for X", W)
    svc.evaluate_completion(W)
    (text,) = [text for text in _received(S) if text != "something else"]
    assert (MAYBE in text) == (other in ("question", "plain message"))


def test_a_check_that_fails_does_not_stop_the_delivery(pane, monkeypatch, caplog):
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    pane.answers("answer for C")
    _ask(X, "question from X")
    broken = MagicMock(side_effect=RuntimeError("secret text"))
    with monkeypatch.context() as patch:
        patch.setattr(svc, "_last_response", broken)
        assert pane.box.deliver_pending(S) == 1
    assert broken.called
    assert pane.typed[-1] == (S, "question from X")
    assert "secret text" not in caplog.text
    pane.answers("answer for X")
    svc.evaluate_completion(S)
    for caller in (C, X):
        assert MAYBE in _received(caller)[0]


@pytest.mark.parametrize("callers", [(C, X), (C, X, C), (C, C, X)])
def test_a_check_that_fails_once_costs_nobody_their_answer(pane, monkeypatch, callers):
    """The database is locked for a moment, at each step of the check before the second question."""
    questions = [f"question {n}" for n, _ in enumerate(callers)]
    check = svc.evaluate_completion
    for nth in range(1, 40):
        steps = []

        def first_one_fails(*args, **kwargs):
            if steps:
                return check(*args, **kwargs)
            with _fails_once(nth) as seen:
                try:
                    return check(*args, **kwargs)
                finally:
                    steps.extend(seen)

        for caller, question in zip(callers, questions):
            _ask(caller, question)
        pane.box.deliver_pending(S)
        pane.answers("answer to question 0")
        with monkeypatch.context() as patch:
            patch.setattr(svc, "evaluate_completion", first_one_fails)
            assert pane.box.deliver_pending(S) == 1
        for question in questions[1:]:
            assert pane.typed[-1] == (S, question)
            pane.answers(f"answer to {question}")
            _deliver_then_check(pane)
        for caller in (C, X):
            assert _answers_to(caller) == [
                f"answer to {q}" for who, q in zip(callers, questions) if who == caller
            ], (nth, steps[-1])
            assert not any(MAYBE in text for text in _received(caller))
        assert db.list_open_edges_into(S) == []
        if len(steps) < nth:
            break
        with db.SessionLocal() as session:
            session.query(db.InboxModel).delete()
            session.query(db.DelegationEdgeModel).delete()
            session.commit()
    assert nth > 10


def test_a_question_that_can_never_be_typed_does_not_change_the_answer_before_it(pane):
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    pane.answers("answer for C")
    _ask(X, "question from X")
    inbox_module.terminal_service.dispatch_input.side_effect = RuntimeError("pane is gone")
    pane.box.deliver_pending(S)
    (text,) = _received(C)
    assert text.endswith("---\nanswer for C") and MAYBE not in text


@ORDERS
def test_replies_typed_together_still_leave_each_caller_its_own_answer(pane, idle, together):
    """S asked W for C. W's reply, a note and then X's question wait for S (#1904).

    X's question gets a turn of its own, so C and X each get their own answer.
    """
    _ask(C, "question from C")
    idle(pane)
    _ask(S, "please check", receiver=W)
    pane.answers("I am waiting for W.")
    _ask(W, "the result from W", expect_reply=False)
    _ask(Y, "just so you know", expect_reply=False)
    _ask(X, "question from X")
    idle(pane)
    assert len(pane.typed) == 2  # W's reply and the note came in one turn
    pane.answers("answer for C")
    idle(pane)
    assert pane.typed[-1] == (S, "question from X")
    pane.answers("answer for X")
    idle(pane)
    assert (_answers_to(C), _answers_to(X)) == (["answer for C"], ["answer for X"])
    assert not any(MAYBE in text for text in _received(C) + _received(X))


@pytest.mark.parametrize("moment", ["before the choice", "before the claim"])
def test_a_note_read_at_the_last_moment_lets_no_question_past_the_answer_check(
    pane, together, moment
):
    """The check for C's answer was made for the note, not for the question behind it (#1904)."""
    _ask(C, "question from C")
    pane.box.deliver_pending(S)
    pane.answers("answer for C")
    note = _ask(Y, "just so you know", expect_reply=False)
    _ask(X, "question from X")
    _ask(Y, "one more thing", expect_reply=False)
    provider = inbox_module.provider_manager.get_provider.return_value

    def the_agent_marks_the_note(_terminal_id):
        db.mark_messages_read(S, [note])
        return provider if moment == "before the choice" else True

    if moment == "before the choice":
        inbox_module.provider_manager.get_provider.side_effect = the_agent_marks_the_note
    else:
        inbox_module.terminal_service.input_box_is_empty.side_effect = the_agent_marks_the_note
    assert pane.box.deliver_pending(S) == 0
    assert len(pane.typed) == 1
    pane.box.deliver_pending(S)
    assert pane.typed[-1] == (S, "question from X")
    pane.answers("answer for X")
    pane.box.deliver_pending(S)
    pane.answers("noted")
    svc.evaluate_completion(S)
    assert _answers_to(C) == ["answer for C"]
    assert "answer for C" not in _answers_to(X) and len(_answers_to(X)) == 1
    assert not any(MAYBE in text for text in _received(C))
