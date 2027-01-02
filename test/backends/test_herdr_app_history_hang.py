"""herdr-app: a history read that hangs marks its terminal and holds nothing else."""

import threading
import time
from test.backends.hanging_hc import HangingCore

import pytest

from cli_agent_orchestrator.backends import herdr_app_backend as module
from cli_agent_orchestrator.backends.base import (
    HistoryUnavailableError,
    InputNotSentError,
    only_looking,
)
from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

A, B = ("cao-a", "w1"), ("cao-a", "w2")


def until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.005)


def in_time(call, seconds=30.0):
    """The result of ``call``, which must not wait for something that this test still holds."""
    done = []
    thread = threading.Thread(target=lambda: done.append(call()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "it waits"
    return done[0]


def look(backend, window=A):
    """A history read for a person who looks. None: there is only the screen for now."""
    token = only_looking.set(True)
    try:
        return backend.get_history(*window)
    except HistoryUnavailableError:
        return None
    finally:
        only_looking.reset(token)


@pytest.fixture
def core(monkeypatch):
    monkeypatch.setattr(module, "RPC_TIMEOUT_S", 10.0)
    monkeypatch.setattr(module, "HISTORY_TRY_EVERY_S", 0.02)
    core = HangingCore()
    core.a, core.b = core.add("w1", "aaaa0001"), core.add("w2", "aaaa0002")
    yield core
    for address in (core.a, core.b):
        core.free(address)


@pytest.fixture
def backend(core):
    return core.backend()


@pytest.fixture
def marked(core, backend):
    core.hang(core.a)
    with pytest.raises(HistoryUnavailableError):
        backend.get_history(*A)
    return backend


class TestTheMark:
    def test_it_lasts_until_a_history_read_works_again(self, core, marked):
        assert marked.history_unavailable("aaaa0001") is True
        assert marked.history_unavailable("aaaa0002") is False
        core.free(core.a)
        until(lambda: not marked.history_unavailable("aaaa0001"))
        assert marked.get_history(*A) == "history\n" + core.SCREEN

    def test_asking_for_the_mark_does_not_call_the_core(self, core, marked):
        """A page asks for each of its terminals, again and again."""
        lists = len(core.calls_to("terminal.list"))
        for _ in range(5):
            assert marked.history_unavailable("aaaa0001") is True
            assert marked.history_unavailable("aaaa0002") is False
        assert len(core.calls_to("terminal.list")) == lists

    def test_reads_do_not_pile_up_behind_the_stuck_one(self, core, marked):
        until(lambda: core.waiting[core.a] == 2)  # the stuck one and the one try
        for _ in range(20):
            with pytest.raises(HistoryUnavailableError):
                marked.get_history(*A, full_history=True)
        time.sleep(0.2)
        assert core.most_waiting == 2

    def test_a_marked_terminal_is_refused_without_asking_the_core(self, core, marked):
        reads = core.full_reads(core.a)
        with pytest.raises(HistoryUnavailableError):
            marked.get_history(*A)
        assert core.full_reads(core.a) == reads

    def test_it_ends_after_the_limit_and_the_next_read_finds_out_again(
        self, core, backend, monkeypatch
    ):
        monkeypatch.setattr(module, "HISTORY_MARK_MAX_S", 0.3)
        core.hang(core.a)
        with pytest.raises(HistoryUnavailableError):
            backend.get_history(*A)
        until(lambda: not backend.history_unavailable("aaaa0001"))
        reads = core.history_reads(core.a)
        with pytest.raises(HistoryUnavailableError):
            backend.get_history(*A)
        assert core.history_reads(core.a) == reads + 1
        assert backend.history_unavailable("aaaa0001") is True

    def test_a_busy_terminals_answer_is_no_proof(self, core, backend, monkeypatch):
        """While the agent works, the core answers from the screen without the input queue."""
        real, busy, asked = core.call, [True], []

        def call(method, params=None, timeout=10.0):
            if method != "terminal.read" or not params["lines"]:
                return real(method, params, timeout)
            asked.append(params["lines"])
            if len(asked) == 1:
                raise module.TerminalReplyTimeoutError("lost")
            if busy[0]:
                return {"text": core.SCREEN, "how": "screen", "why": "working"}
            return real(method, params, timeout)

        monkeypatch.setattr(core, "call", call)
        with pytest.raises(HistoryUnavailableError):
            backend.get_history(*A)
        until(lambda: len(asked) >= 4)
        assert backend.history_unavailable("aaaa0001") is True
        busy[0] = False
        until(lambda: not backend.history_unavailable("aaaa0001"))

    def test_it_ends_when_the_terminal_is_gone(self, core, marked):
        del core.terminals[core.a]
        core.free(core.a)
        line = marked._lines[core.a]
        until(lambda: not line.stuck)

    def test_another_failed_read_sets_no_mark(self, core, backend):
        core.fail_methods.add("terminal.read")
        with pytest.raises(HcRpcError):
            backend.get_history(*A)
        assert backend.history_unavailable("aaaa0001") is False

    def test_a_screen_read_that_times_out_sets_no_mark(self, core, backend, monkeypatch):
        real = core.call

        def lost(method, params=None, timeout=10.0):
            if method == "terminal.read":
                raise module.TerminalReplyTimeoutError("lost")
            return real(method, params, timeout)

        monkeypatch.setattr(core, "call", lost)
        with pytest.raises(module.TerminalReplyTimeoutError) as raised:
            backend.get_history(*A, visible_only=True)
        assert not isinstance(raised.value, HistoryUnavailableError)
        assert backend.history_unavailable("aaaa0001") is False


def test_the_screen_is_read_without_scrolling(core, marked):
    assert marked.get_history(*A, visible_only=True) == core.SCREEN
    assert core.calls_to("terminal.read")[-1]["lines"] == 0


def test_an_ordinary_read_of_a_working_agent_gives_its_screen(core, backend):
    """Only an answer may not come from it. CAO also reads before it types, for one."""
    core.only_screen[core.a] = "working"
    assert backend.get_history(*A) == core.SCREEN


def test_another_terminal_does_not_wait_for_the_stuck_read(core, backend):
    core.timeout_scale = 100.0  # the stuck read ends only when the test lets it
    core.hang(core.a)
    stuck = threading.Thread(target=backend.get_history, args=A, daemon=True)
    stuck.start()
    until(lambda: core.waiting[core.a] == 1)
    assert in_time(lambda: backend.get_history(*B)) == "history\n" + core.SCREEN
    in_time(lambda: backend.send_keys(*B, "hello"))
    assert in_time(lambda: backend.get_native_status(*B)) is not None
    assert stuck.is_alive()
    core.free(core.a)
    stuck.join()


@pytest.mark.parametrize("held_by", ["read", "typing"])
def test_a_person_who_looks_never_waits_for_the_turn(core, backend, monkeypatch, held_by):
    """Each one that waited would hold a thread that all terminals share."""
    monkeypatch.setattr(module, "RPC_TIMEOUT_S", 1000.0)
    monkeypatch.setattr(module, "INPUT_TIMEOUT_S", 1000.0)
    core.timeout_scale = 1.0
    core.hang(core.a)
    hold = (
        (lambda: backend.get_history(*A))
        if held_by == "read"
        else (lambda: backend.send_keys(*A, "hello"))
    )
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    until(lambda: core.a in backend._lines and backend._lines[core.a]._busy)
    assert in_time(lambda: look(backend)) is None
    assert backend.history_unavailable("aaaa0001") is False, "busy is no hang"
    assert holder.is_alive()
    core.free(core.a)
    holder.join()
    assert look(backend) == "history\n" + core.SCREEN


class TestAfterTheHang:
    """Waiting input goes first: a slow read of somebody who looks could start the next mark."""

    def over(self, core, backend):
        core.free(core.a)
        until(lambda: not backend.history_unavailable("aaaa0001"))

    def marked_by_a_look(self, core, backend):
        core.hang(core.a)
        assert look(backend) is None
        assert backend.history_unavailable("aaaa0001") is True

    def test_those_who_look_come_later_and_a_slow_read_gets_its_time(self, core, backend):
        self.marked_by_a_look(core, backend)
        assert backend.history_unavailable("aaaa0001", wanted=True) is True
        self.over(core, backend)
        core.slow[core.a] = 25.0
        reads = core.full_reads(core.a)
        assert look(backend) is None
        assert core.full_reads(core.a) == reads
        assert backend.get_history(*A) == "history\n" + core.SCREEN
        backend.send_keys(*A, "hello")
        assert core.typed == ["hello"]
        assert backend.history_unavailable("aaaa0001") is False

    @pytest.mark.parametrize("who", ["a send", "a read"])
    def test_a_refused_send_or_read_counts_as_waiting(self, core, backend, who):
        self.marked_by_a_look(core, backend)
        with pytest.raises(HistoryUnavailableError):
            backend.send_keys(*A, "hello") if who == "a send" else backend.get_history(*A)
        self.over(core, backend)
        assert look(backend) is None

    def test_nobody_waits_so_everybody_can_look(self, core, backend):
        self.marked_by_a_look(core, backend)
        self.over(core, backend)
        assert look(backend) == "history\n" + core.SCREEN

    def test_it_lasts_only_for_a_time(self, core, backend, monkeypatch):
        monkeypatch.setattr(module, "HISTORY_FIRST_S", 0.2)
        self.marked_by_a_look(core, backend)
        backend.history_unavailable("aaaa0001", wanted=True)
        self.over(core, backend)
        until(lambda: look(backend) is not None)


class TestTyping:
    def test_nothing_goes_to_the_core_while_marked(self, core, marked):
        for send in (
            lambda: marked.send_keys(*A, "hello"),
            lambda: marked.send_keys(*A, "1", enter_count=0),
            lambda: marked.send_special_key(*A, "Enter"),
        ):
            with pytest.raises(InputNotSentError):
                send()
        assert core.calls_to("terminal.send") == core.calls_to("terminal.keys") == []
        core.free(core.a)
        until(lambda: not marked.history_unavailable("aaaa0001"))
        assert core.typed == [], "nothing may come in late"

    @pytest.mark.parametrize("what", ["text", "key"])
    def test_a_send_during_the_first_seconds_of_a_hang_is_not_sent(self, core, backend, what):
        """The mark is not set yet: the send must not queue up behind the read in the core."""
        core.hang(core.a)
        stuck = threading.Thread(
            target=lambda: pytest.raises(HistoryUnavailableError, backend.get_history, *A)
        )
        stuck.start()
        until(lambda: core.waiting[core.a] == 1)
        with pytest.raises(InputNotSentError):
            if what == "text":
                backend.send_keys(*A, "hello")
            else:
                backend.send_special_key(*A, "Enter")
        stuck.join()
        core.free(core.a)
        until(lambda: not backend.history_unavailable("aaaa0001"))
        assert core.typed == []

    def test_a_send_waits_for_a_read_that_works(self, core, backend):
        core.timeout_scale = 0.1
        core.hang(core.a)
        read = threading.Thread(target=backend.get_history, args=A)
        read.start()
        until(lambda: core.waiting[core.a] == 1)
        send = threading.Thread(target=backend.send_keys, args=(*A, "hello"))
        send.start()
        core.free(core.a)
        send.join()
        read.join()
        assert core.typed == ["hello"]

    def test_no_history_read_starts_while_text_is_being_typed(self, core, backend, monkeypatch):
        """A read that hangs there would hold a send that waits for a person's draft."""
        monkeypatch.setattr(module, "RPC_TIMEOUT_S", 0.05)
        typing, go_on = threading.Event(), threading.Event()
        real = core.call

        def slow_send(method, params=None, timeout=10.0):
            if method == "terminal.send":
                typing.set()
                assert go_on.wait(5)
            return real(method, params, timeout)

        monkeypatch.setattr(core, "call", slow_send)
        send = threading.Thread(target=backend.send_keys, args=(*A, "hello"))
        send.start()
        assert typing.wait(5)
        with pytest.raises(HistoryUnavailableError):
            backend.get_history(*A)
        assert core.history_reads(core.a) == 0
        assert backend.history_unavailable("aaaa0001") is False, "typing is no hang"
        assert backend.get_history(*A, visible_only=True) == core.SCREEN
        go_on.set()
        send.join()
        assert core.typed == ["hello"]
        assert backend.get_history(*A) == "history\n" + core.SCREEN

    def test_a_send_that_was_lost_for_another_reason_may_still_have_been_typed(
        self, core, backend, monkeypatch
    ):
        real = core.call

        def lost(method, params=None, timeout=10.0):
            if method == "terminal.send":
                raise module.TerminalReplyTimeoutError("lost")
            return real(method, params, timeout)

        monkeypatch.setattr(core, "call", lost)
        with pytest.raises(module.TerminalReplyTimeoutError) as raised:
            backend.send_keys(*A, "hello")
        assert not isinstance(raised.value, InputNotSentError)
