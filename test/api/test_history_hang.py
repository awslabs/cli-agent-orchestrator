"""A terminal whose history read hangs (herdr-app): its output, messages, answers and status.

The real API, inbox, terminal service, Claude Code provider and database run on a stand-in core
(``HangingCore``). Claude Code reads the history once before every input.
"""

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from test.backends.hanging_hc import HangingCore
from test.backends.test_herdr_app_history_hang import until
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from cli_agent_orchestrator.backends import herdr_app_backend, registry
from cli_agent_orchestrator.backends.base import HISTORY_UNAVAILABLE, HistoryUnavailableError
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.inbox_service import InboxService, inbox_service
from cli_agent_orchestrator.services.status_monitor import status_monitor

A, B, SENDER = "aaaa0001", "aaaa0002", "cccc0003"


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
        core=core, client=client, hang=lambda: core.hang(addresses[A]), free=free, row=row
    )
    for address in addresses.values():
        core.free(address)
    for terminal_id in (A, B, SENDER):
        provider_manager._providers.pop(terminal_id, None)
        status_monitor.clear_terminal(terminal_id)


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

    def test_the_screen_is_not_the_agents_last_answer(self, marked, monkeypatch):
        """Also when the screen holds something that looks like one."""
        monkeypatch.setattr(HangingCore, "SCREEN", "⏺ the end of a longer answer")
        answer = marked.client.get(f"/terminals/{A}/output?mode=last").json()["output"]
        assert answer.startswith(terminal_service.RAW_PANE_MARKERS)
        assert HISTORY_UNAVAILABLE in answer.splitlines()[0]
        assert answer.endswith("the end of a longer answer")

    def test_a_raw_screen_that_may_not_be_shown_stays_hidden(self, marked, monkeypatch):
        provider = MagicMock(allow_raw_transcript_fallback=False, extraction_tail_lines=None)
        monkeypatch.setattr(provider_manager, "get_provider", lambda _id: provider)
        answer = marked.client.get(f"/terminals/{A}/output?mode=last")
        assert answer.status_code == 500
        assert HISTORY_UNAVAILABLE in answer.json()["detail"]
        assert marked.core.SCREEN not in answer.text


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
