"""A terminal whose history read hangs (herdr-app): its output, messages, answers and status.

The real API, inbox, terminal service, Claude Code provider and database run on a stand-in core
(``HangingCore``). Claude Code reads the history once before every input.
"""

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from test.backends.hanging_hc import HangingCore
from test.backends.test_herdr_app_history_hang import in_time, until
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.backends import herdr_app_backend, registry
from cli_agent_orchestrator.backends.base import HISTORY_UNAVAILABLE, HistoryUnavailableError
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import agent_step
from cli_agent_orchestrator.services import delegation_callback_service as delegation
from cli_agent_orchestrator.services import memory_briefing, terminal_service
from cli_agent_orchestrator.services.inbox_service import InboxService, inbox_service
from cli_agent_orchestrator.services.status_monitor import status_monitor

A, B, SENDER = "aaaa0001", "aaaa0002", "cccc0003"
ANSWER = "the whole answer"
REAL_INJECT = terminal_service.inject_memory_context  # the ``cao`` fixture replaces it


@pytest.fixture
def cao(isolated_memory_db, client, monkeypatch):
    monkeypatch.setattr(herdr_app_backend, "HISTORY_TRY_EVERY_S", 0.02)
    monkeypatch.setattr(InboxService, "_confirm_submitted", lambda *_a, **_k: True)
    monkeypatch.setattr(terminal_service, "inject_memory_context", lambda text, *_a, **_k: text)
    core = HangingCore()
    addresses = {A: core.add("w1", A), B: core.add("w2", B)}
    monkeypatch.setattr(registry, "_backend", core.backend())
    for terminal_id, window in ((A, "w1"), (B, "w2"), (SENDER, "w3")):
        database.create_terminal(terminal_id, "cao-a", window, "claude_code")

    def free():
        core.free(addresses[A])
        until(lambda: not registry.get_backend().history_unavailable(A))

    def row(message_id):
        with database.SessionLocal() as db:
            found = db.get(database.InboxModel, message_id)
            return found.status, found.delivery_attempts

    yield SimpleNamespace(
        core=core,
        client=client,
        hang=lambda: core.hang(addresses[A]),
        free=free,
        row=row,
        addresses=addresses,
    )
    for address in addresses.values():
        core.free(address)
    for terminal_id in (A, B, SENDER):
        provider_manager._providers.pop(terminal_id, None)
        status_monitor.clear_terminal(terminal_id)


@pytest.fixture
def extracts(cao, monkeypatch):
    """A provider that finds ``ANSWER`` in the history only. ``refused``: reads that had none."""
    refused, first_refusal = [], threading.Event()
    provider = provider_manager.get_provider(A)
    monkeypatch.setattr(
        provider,
        "extract_last_message_from_script",
        lambda text: ANSWER if text.startswith("history") else "a wrong answer from the screen",
    )
    real = terminal_service.get_output

    def get_output(*args):
        try:
            return real(*args)
        except HistoryUnavailableError:
            refused.append(args)
            first_refusal.set()
            raise

    monkeypatch.setattr(terminal_service, "get_output", get_output)
    return SimpleNamespace(refused=refused, first_refusal=first_refusal)


@pytest.fixture
def marked(cao):
    cao.hang()
    assert cao.client.get(f"/terminals/{A}/output").status_code == 200
    return cao


def _post(cao, text="a message", receiver=A):
    answer = cao.client.post(
        f"/terminals/{receiver}/inbox/messages", params={"sender_id": SENDER, "message": text}
    )
    assert answer.status_code == 200
    return answer.json()


class TestOutput:
    def test_the_full_output_is_the_screen_and_says_so(self, cao):
        url = f"/terminals/{A}/output?mode=full"
        assert cao.client.get(url).json()["output"] == f"history\n{cao.core.SCREEN}"
        cao.hang()
        for _ in range(2):  # the read that times out, and one while marked
            answer = cao.client.get(url)
            assert answer.status_code == 200
            assert answer.json()["output"] == (
                f"[{HISTORY_UNAVAILABLE}. This is only its screen]\n{cao.core.SCREEN}"
            )
        cao.free()
        assert cao.client.get(url).json()["output"] == f"history\n{cao.core.SCREEN}"

    def test_the_last_answer_is_refused_for_now(self, cao, monkeypatch):
        """A screen is no answer, also when it holds something that looks like one."""
        monkeypatch.setattr(HangingCore, "SCREEN", "⏺ the end of a longer answer")
        monkeypatch.setattr(main, "_TURN_WAIT_S", 0.0)
        cao.hang()
        for _ in range(2):  # the read that times out, and one while marked
            answer = cao.client.get(f"/terminals/{A}/output?mode=last")
            assert answer.status_code == 503
            assert answer.json()["detail"] == f"{HISTORY_UNAVAILABLE}. Try again in a few minutes."

    @pytest.mark.parametrize("seconds, status", [(9.9, 200), (10.0, 503)])
    def test_the_last_answer_waits_a_little_for_its_turn(
        self, cao, extracts, monkeypatch, seconds, status
    ):
        """Another read or a message is no hang: this was never refused before."""
        clock = [0.0]
        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(herdr_app_backend, "RPC_TIMEOUT_S", 10_000.0)  # no thread waits
        line = registry.get_backend()._line(cao.addresses[A])
        line.take(0)
        answers = []
        url = f"/terminals/{A}/output?mode=last"
        ask = threading.Thread(target=lambda: answers.append(cao.client.get(url)), daemon=True)
        ask.start()
        try:
            assert extracts.first_refusal.wait(60)
            clock[0] = seconds
            if status == 200:
                line.free()
            ask.join(60)
        finally:
            line.free()  # also ends a request that waits for ever
        assert answers[0].status_code == status
        assert status == 503 or answers[0].json()["output"] == ANSWER

    @pytest.mark.parametrize("why", ["working", "blocked", "error", None])
    def test_who_asks_gets_what_the_screen_of_a_working_agent_shows(self, cao, monkeypatch, why):
        """``cao session status`` shows it all day. The core gives only the screen then."""
        monkeypatch.setattr(HangingCore, "SCREEN", "⏺ the end of a longer answer")
        cao.core.only_screen[cao.addresses[A]] = why
        answer = cao.client.get(f"/terminals/{A}/output?mode=last")
        assert (answer.status_code, answer.json()["output"]) == (200, "the end of a longer answer")
        assert cao.client.get(f"/terminals/{A}/output").json()["output"] == cao.core.SCREEN
        assert registry.get_backend().history_unavailable(A) is False, "that is no hang"

    def test_the_last_answer_is_read_also_in_the_time_after_a_hang(self, cao, extracts):
        """Who asks for it needs it, unlike a page that shows the output."""
        cao.hang()
        assert cao.client.get(f"/terminals/{A}/output").json()["output"].startswith("[")
        assert registry.get_backend().history_unavailable(A, wanted=True) is True
        cao.free()
        assert cao.client.get(f"/terminals/{A}/output").json()["output"].startswith("[")
        extracts.refused.clear()
        answer = cao.client.get(f"/terminals/{A}/output?mode=last")
        assert (answer.status_code, extracts.refused) == (200, [])
        assert answer.json()["output"] == ANSWER


class TestMessages:
    @pytest.mark.parametrize("known", [True, False], ids=["marked", "the-send-finds-out"])
    def test_a_message_waits_and_is_typed_once(self, cao, known):
        cao.hang()
        if known:
            cao.client.get(f"/terminals/{A}/output")
        sent = _post(cao)
        assert (sent["delivery"], sent["success"], sent["error"]) == ("queued", True, None)
        for _ in range(5):  # more often than a message may fail
            inbox_service.deliver_pending(A)
        assert cao.row(sent["message_id"]) == (MessageStatus.PENDING.value, 0)
        assert cao.core.typed == []
        cao.free()
        _make_old(sent["message_id"])
        for _ in range(3):
            inbox_service.reconcile_orphaned_messages()
        assert cao.core.texts == ["a message"]
        assert cao.row(sent["message_id"])[0] == MessageStatus.DELIVERED.value
        assert database.get_inbox_messages(SENDER) == [], "no notice of a failure"

    def test_a_held_message_has_no_effect_before_it_is_typed(self, marked, monkeypatch):
        _post(marked)
        claimed = MagicMock()
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.inbox_service.update_message_status", claimed
        )
        inbox_service.deliver_pending(A)
        claimed.assert_not_called()

    def test_slow_reads_of_a_page_do_not_hold_a_message_for_ever(self, cao):
        """The page reads again and again, and each read takes longer than the time limit."""
        cao.core.slow[cao.addresses[A]] = 25.0

        def page():
            return cao.client.get(f"/terminals/{A}/output").json()["output"]

        assert page().startswith("[")
        sent = _post(cao)
        assert sent["delivery"] == "queued"
        until(lambda: not registry.get_backend().history_unavailable(A))
        reads = cao.core.full_reads(cao.addresses[A])
        assert page().startswith("[")
        assert cao.core.full_reads(cao.addresses[A]) == reads, "the message goes first"
        _make_old(sent["message_id"])
        inbox_service.reconcile_orphaned_messages()
        assert cao.core.texts == ["a message"]

    def test_another_terminal_gets_its_message(self, marked):
        assert _post(marked, receiver=B)["delivery"] == "delivered"
        assert marked.core.texts == ["a message"]


def _make_old(message_id):
    """Old enough for the sweep that looks after waiting messages."""
    with database.SessionLocal() as db:
        old = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.query(database.InboxModel).filter_by(id=message_id).update({"created_at": old})
        db.commit()


class TestAPersonsAnswer:
    @pytest.mark.parametrize("known", [True, False], ids=["marked", "the-send-finds-out"])
    def test_text_is_refused_in_plain_words(self, cao, known):
        cao.hang()
        if known:
            cao.client.get(f"/terminals/{A}/output")
        answer = cao.client.post(f"/terminals/{A}/input", params={"message": "yes"})
        assert answer.status_code == 409
        assert answer.json()["detail"] == (
            f"{HISTORY_UNAVAILABLE}. Nothing was typed: try again in a few minutes."
        )
        cao.free()
        assert cao.core.typed == []

    def test_a_refused_send_does_not_spend_the_memory_block(self, marked, monkeypatch):
        """CAO adds the block to one input only, so it must be the one that is typed."""
        inject = MagicMock(side_effect=lambda text, *_a, **_k: text)
        monkeypatch.setattr(terminal_service, "inject_memory_context", inject)
        marked.client.post(f"/terminals/{A}/input", params={"message": "yes"})
        inject.assert_not_called()

    def test_a_send_that_finds_the_hang_gives_the_memory_back(self, cao, monkeypatch):
        """Claude Code reads the history after the memory step, so this refusal comes late."""
        monkeypatch.setattr(terminal_service, "inject_memory_context", REAL_INJECT)
        monkeypatch.setattr(
            terminal_service,
            "_inject_start_memory",
            lambda text, _id, _frozen, briefing="": f"MEMORY {briefing} {text}",
        )
        monkeypatch.setattr(terminal_service, "_memory_injected_terminals", set())
        monkeypatch.setattr(memory_briefing, "_pending_blocks", {A: "BRIEFING"})

        def send(text):
            return cao.client.post(f"/terminals/{A}/input", params={"message": text}).status_code

        cao.hang()
        assert send("one") == 409
        cao.free()
        assert [send("two"), send("three")] == [200, 200]
        assert cao.core.texts == ["MEMORY BRIEFING two", "three"]

    def test_a_key_is_refused_in_plain_words(self, marked):
        answer = marked.client.post(f"/terminals/{A}/key", params={"key": "Enter"})
        assert answer.status_code == 409 and "Nothing was typed" in answer.json()["detail"]
        marked.free()
        assert marked.core.typed == []

    def test_the_answer_to_a_prompt_is_refused_in_plain_words(self, marked):
        """And not with "the visible prompt has changed"."""
        answer = marked.client.post(
            f"/terminals/{A}/answer", json={"answer": "1", "status_generation": 1}
        )
        assert answer.status_code == 409 and "Nothing was typed" in answer.json()["detail"]


class TestAnAnswerToAPrompt:
    """The hang is found while CAO checks that the question is still the same one."""

    def ask(self, cao, **change):
        body = {"key": "Enter", "status_generation": 3, **self.seen, **change}
        return cao.client.post(f"/terminals/{A}/answer", json=body)

    @pytest.fixture(autouse=True)
    def waiting(self, cao, monkeypatch):
        terminal = {"status": "waiting_user_answer", "status_generation": 3}
        terminal.update(provider="codex", output_generation=1)
        monkeypatch.setattr(terminal_service, "get_terminal", lambda _id: dict(terminal))
        main._answered_generations.pop(A, None)
        options = cao.client.get(f"/terminals/{A}/answer-options").json()
        self.seen = {k: options[k] for k in ("prompt_digest", "server_run_id")}
        yield
        main._answered_generations.pop(A, None)

    def test_the_reason_is_the_hang_and_the_same_answer_works_later(self, cao):
        cao.hang()
        answer = self.ask(cao)
        assert answer.status_code == 409
        assert answer.json()["detail"] == (
            f"{HISTORY_UNAVAILABLE}. Nothing was typed: try again in a few minutes."
        )
        cao.free()
        assert cao.core.typed == []
        assert self.ask(cao).status_code == 200
        assert cao.core.typed == ["enter"]

    def test_the_check_of_the_question_is_as_strict_as_before(self, cao):
        for change in (
            {"prompt_digest": "0" * 64},
            {"server_run_id": "another"},
            {"status_generation": 2},
        ):
            answer = self.ask(cao, **change)
            assert answer.status_code == 409
            assert answer.json()["detail"] == "The visible prompt has changed"
        assert cao.core.typed == []

    def test_there_are_no_quick_replies_for_now(self, cao):
        cao.hang()
        answer = cao.client.get(f"/terminals/{A}/answer-options")
        assert answer.status_code == 503 and HISTORY_UNAVAILABLE in answer.json()["detail"]

    @pytest.mark.parametrize("seconds, status", [(9.9, 200), (10.0, 503)])
    def test_quick_replies_wait_a_little_for_their_turn(self, cao, monkeypatch, seconds, status):
        """Another read or input is no hang. No thread waits: all requests share the threads."""
        clock, refused = [0.0], threading.Event()
        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        monkeypatch.setattr(herdr_app_backend, "RPC_TIMEOUT_S", 10_000.0)
        real = terminal_service.get_output

        def get_output(*args):
            try:
                return real(*args)
            except HistoryUnavailableError:
                refused.set()
                raise

        monkeypatch.setattr(terminal_service, "get_output", get_output)
        line = registry.get_backend()._line(cao.addresses[A])
        line.take(0)
        answers = []
        url = f"/terminals/{A}/answer-options"
        ask = threading.Thread(target=lambda: answers.append(cao.client.get(url)), daemon=True)
        ask.start()
        try:
            assert refused.wait(60)
            clock[0] = seconds
            if status == 200:
                line.free()
            ask.join(60)
        finally:
            line.free()
        assert answers[0].status_code == status
        assert status == 503 or answers[0].json()["prompt_digest"] == self.seen["prompt_digest"]

    def test_quick_replies_do_not_wait_for_a_hang(self, cao, monkeypatch):
        cao.hang()
        cao.client.get(f"/terminals/{A}/output")
        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: 0.0))  # for ever
        answer = in_time(lambda: cao.client.get(f"/terminals/{A}/answer-options"))
        assert answer.status_code == 503

    def test_quick_replies_are_there_also_in_the_time_after_a_hang(self, cao, monkeypatch):
        """That time is kept for who needs the terminal, and the answer needs them."""
        cao.hang()
        cao.client.get(f"/terminals/{A}/output")
        assert registry.get_backend().history_unavailable(A, wanted=True) is True
        cao.free()
        assert cao.client.get(f"/terminals/{A}/output").json()["output"].startswith("[")
        monkeypatch.setattr(main, "_TURN_WAIT_S", 0.0)
        assert cao.client.get(f"/terminals/{A}/answer-options").status_code == 200


class TestAWaitingCaller:
    """B gave A a task and waits. A is done, and its answer can't be read for now."""

    @pytest.fixture(autouse=True)
    def done(self, cao, extracts, monkeypatch):
        monkeypatch.setattr(status_monitor, "started_on_last_input", lambda _id: True)
        monkeypatch.setattr(delegation, "_deliver", lambda *_args: None)  # a background thread
        database.create_delegation_edge(B, A, EdgeSource.ASSIGN)
        database.arm_typed_edges()
        with database.SessionLocal() as db:
            db.query(database.DelegationEdgeModel).update(
                {"delivered_at": datetime.now(timezone.utc)}
            )
            db.commit()
        yield
        delegation._unread_since.clear()

    def told(self):
        return [m.message for m in database.get_inbox_messages(B)]

    def test_it_gets_the_answer_when_it_can_be_read(self, cao):
        cao.hang()
        for _ in range(3):
            delegation.sweep()
        assert self.told() == []
        assert len(database.list_open_edges_into(A)) == 1
        cao.free()
        delegation.sweep()
        (notice,) = self.told()
        assert notice.endswith(f"---\n{ANSWER}")

    def test_it_gets_no_screen_of_a_worker_that_works_again(self, cao):
        cao.core.only_screen[cao.addresses[A]] = "working"
        delegation.sweep()
        assert self.told() == []
        del cao.core.only_screen[cao.addresses[A]]
        delegation.sweep()
        assert self.told()[0].endswith(f"---\n{ANSWER}")

    def test_it_is_told_without_the_answer_after_the_time_limit(self, cao, monkeypatch):
        cao.hang()
        assert delegation.evaluate_completion(A) == 0
        monkeypatch.setattr(delegation, "UNREAD_ANSWER_WAIT_S", 0.0)
        assert delegation.evaluate_completion(A) == 1
        (notice,) = self.told()
        assert notice.endswith("---\n(last response could not be read)")
        assert "The worker is still running" in notice

    def test_an_old_wait_does_not_shorten_the_next_one(self, cao):
        """The worker replied by itself during the hang, so nobody waited any longer."""
        cao.hang()
        assert delegation.evaluate_completion(A) == 0
        (edge,) = database.list_open_edges_into(A)
        database.close_delegation_edge(edge.id, EdgeState.REPLIED)
        assert delegation.evaluate_completion(A) == 0
        assert A not in delegation._unread_since

    def test_a_new_question_waits_so_it_does_not_cover_the_answer(self, cao):
        cao.hang()
        answer = cao.client.post(
            f"/terminals/{A}/inbox/messages",
            params={"sender_id": SENDER, "message": "a question", "expect_reply": True},
        ).json()
        assert answer["delivery"] == "queued"
        assert (self.told(), cao.core.texts) == ([], [])
        cao.free()
        _make_old(answer["message_id"])
        inbox_service.reconcile_orphaned_messages()
        assert self.told()[0].endswith(ANSWER)
        assert "a question" in cao.core.texts

    def test_a_message_without_a_question_does_not_cover_the_answer_either(self, cao):
        """Else the caller would get the answer to that message as if it were its own."""
        cao.hang()
        delegation.sweep()
        sent = _post(cao, "for your information")
        cao.free()
        _make_old(sent["message_id"])
        inbox_service.reconcile_orphaned_messages()
        assert self.told()[0].endswith(f"---\n{ANSWER}")
        assert "for your information" in cao.core.texts

    def test_it_waits_also_when_the_terminal_is_only_busy(self, cao, monkeypatch):
        """Another read took all the time: no hang is known, so the message could be typed."""
        real = terminal_service.get_output
        monkeypatch.setattr(
            terminal_service, "get_output", MagicMock(side_effect=HistoryUnavailableError)
        )
        question = {"sender_id": SENDER, "message": "a question", "expect_reply": True}
        sent = cao.client.post(f"/terminals/{A}/inbox/messages", params=question).json()
        assert (sent["delivery"], cao.core.texts) == ("queued", [])
        monkeypatch.setattr(terminal_service, "get_output", real)
        _make_old(sent["message_id"])
        inbox_service.reconcile_orphaned_messages()
        assert self.told()[0].endswith(ANSWER)
        assert "a question" in cao.core.texts

    def test_a_worker_that_ended_sends_no_screen(self, cao):
        cao.hang()
        delegation.handle_worker_ended(A, "ended")
        (notice,) = self.told()
        assert notice.endswith("---\n(last response could not be read)")


@pytest.mark.parametrize("why, reads", [("working", 2), (None, 1)])
def test_a_step_takes_no_answer_from_the_screen_of_a_working_agent(
    cao, extracts, monkeypatch, why, reads
):
    """It would store it as the finished answer. The agent works again, so the step waits."""
    cao.core.only_screen[cao.addresses[A]] = why
    monkeypatch.setattr(agent_step, "_UNREAD_ANSWER_RETRY", 0.0)
    monkeypatch.setattr(agent_step, "_validate_reused_terminal", AsyncMock())
    monkeypatch.setattr(agent_step, "wait_until_status", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_step, "_wait_for_completion", AsyncMock(return_value=0.0))
    monkeypatch.setattr(terminal_service, "send_input", MagicMock())
    real, asked = terminal_service.get_output, []

    def get_output(*args):
        asked.append(args)
        if len(asked) == 2:
            del cao.core.only_screen[cao.addresses[A]]  # it has finished
        return real(*args)

    monkeypatch.setattr(terminal_service, "get_output", get_output)
    result = asyncio.run(
        agent_step.run_agent_step(
            "claude_code", "dev", "the task", reuse_terminal_id=A, teardown=False
        )
    )
    assert len(asked) == reads
    assert result.last_message == (ANSWER if why else "a wrong answer from the screen")


class TestStatus:
    def test_it_stands_next_to_the_normal_status(self, cao):
        def views():
            one = cao.client.get(f"/terminals/{A}").json()
            rows = cao.client.get("/sessions/cao-a").json()["terminals"]
            return [one, *(r for r in rows if r["id"] == A)], [r for r in rows if r["id"] == B]

        before, _ = views()
        assert [v["status"] for v in before] == ["idle", "idle"]
        assert all("history_unavailable" not in v for v in before)
        cao.hang()
        cao.client.get(f"/terminals/{A}/output")
        mine, other = views()
        assert [v["status"] for v in mine] == ["idle", "idle"]
        assert {v["history_unavailable"] for v in mine} == {
            f"{HISTORY_UNAVAILABLE}, so messages wait"
        }
        assert "history_unavailable" not in other[0]
        cao.free()
        assert all("history_unavailable" not in v for v in views()[0])

    def test_a_failed_look_does_not_fail_the_status(self, marked, monkeypatch):
        monkeypatch.setattr(terminal_service, "history_unavailable", MagicMock(side_effect=OSError))
        assert marked.client.get(f"/terminals/{A}").json()["status"] == "idle"


@pytest.mark.parametrize("patient", [True, False])
def test_a_first_task_waits_too(cao, monkeypatch, patient):
    """An agent that CAO just started is not given up while its history can't be read."""
    calls, failures = [], []

    def dispatch(*_args, **_kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise HistoryUnavailableError()
        return 0

    monkeypatch.setattr(terminal_service, "_FIRST_TASK_HISTORY_RETRY_S", 0.0)
    if not patient:
        monkeypatch.setattr(terminal_service, "_FIRST_TASK_HISTORY_WAIT_S", 0.0)
    monkeypatch.setattr(terminal_service, "dispatch_input", dispatch)
    monkeypatch.setattr(
        terminal_service, "_confirm_worker_started_or_resubmit", AsyncMock(return_value=True)
    )

    async def failed(_terminal_id, **kwargs):
        failures.append((kwargs["kind"], kwargs["typed"]))

    monkeypatch.setattr(terminal_service, "_surface_deferred_init_failure", failed)
    provider = MagicMock(shell_baseline=None, requires_execution_evidence=False)
    provider.initialize = AsyncMock(return_value=True)

    async def run():
        terminal_service._schedule_deferred_init(provider, A, "the task", None, None)
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        await asyncio.wait_for(asyncio.gather(*others), 20)

    asyncio.run(run())
    if patient:
        assert (len(calls), failures) == (3, [])
    else:
        assert (len(calls), failures) == (1, [("provider_init_error", False)])


def test_reads_at_the_same_time_wait_for_one_timeout(cao):
    """The web page, the phone and the status ask together: one read in the core, not three."""
    cao.hang()
    answers = []
    url = f"/terminals/{A}/output"
    threads = [
        threading.Thread(target=lambda: answers.append(cao.client.get(url).status_code))
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == [200, 200, 200]
    assert cao.core.most_waiting <= 2  # the stuck read and the one try
