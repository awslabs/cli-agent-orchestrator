"""The Kiro agent is checked again before each send (#1135).

The start check proves which agent runs once. Later the pane can run another one,
for example plan mode. Before CAO types a message it reads the header again:
another agent refuses, a header that stays hidden refuses for now, and keys, answers
to an open dialog and the exit command still work.
"""

import ast
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.inbox import MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.terminal import (
    ProviderExitedInputBlockedError,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers import kiro_cli
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError, read_header
from cli_agent_orchestrator.services import inbox_service, terminal_service

_TID = "1e293d67"
_FIXTURES = Path(__file__).parents[1] / "providers" / "fixtures"
_RULE = "─" * 60


def _capture(name: str) -> str:
    return (_FIXTURES / f"kiro_cli_tui_{name}.txt").read_text(encoding="utf-8")


def _chat(agent: str, conversation: str = "• Done.") -> str:
    return (
        f"{conversation}\n\n{_RULE}\n{agent} · claude-haiku-5.5 · ◔ 4%      ~/project\n\n"
        "›  ask a question or describe a task ↵\n"
    )


_HEALTHY = _chat("developer")
_PLAN = _capture("2_34_2_plan_mode_reconstructed")
_HIDDEN = _capture("2_35_1_v3_approval")
_CHANGED = TerminalInputBlockedReason.AGENT_CHANGED
_UNREADABLE = TerminalInputBlockedReason.IDENTITY_PENDING


@pytest.fixture
def pane(monkeypatch):
    """A real Kiro provider on a fake pane. ``screens`` are the next reads; the last one stays."""
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.batches_inbox_messages.return_value = False
    backend.has_recent_client_input.return_value = False
    backend.get_pane_current_command.return_value = "kiro-cli"
    state = SimpleNamespace(backend=backend, screens=[_HEALTHY], sleeps=[], reads=0)

    def get_history(*_args, **_kwargs):
        state.reads += 1
        screen = state.screens.pop(0) if len(state.screens) > 1 else state.screens[0]
        if isinstance(screen, Exception):
            raise screen
        return screen

    backend.get_history.side_effect = get_history
    monkeypatch.setattr(kiro_cli, "get_backend", lambda: backend)
    monkeypatch.setattr(
        kiro_cli,
        "time",
        SimpleNamespace(sleep=state.sleeps.append, monotonic=time.monotonic, time=time.time),
    )
    state.provider = kiro_cli.KiroCliProvider(_TID, "cao-session", "developer-abcd", "developer")
    return state


@pytest.fixture
def terminal(pane, isolated_memory_db, monkeypatch, tmp_path):
    """``pane`` behind the terminal service, with a row whose identity check passed."""
    database.create_terminal(
        _TID,
        "cao-session",
        "developer-abcd",
        "kiro_cli",
        "developer",
        identity_verified=True,
    )
    pane.status = TerminalStatus.IDLE
    pane.memory = MagicMock(side_effect=lambda message, *_a, **_k: message)
    monkeypatch.setattr(terminal_service, "TERMINAL_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(terminal_service, "get_backend", lambda: pane.backend)
    monkeypatch.setattr(terminal_service, "inject_memory_context", pane.memory)
    monkeypatch.setattr(
        terminal_service.provider_manager, "get_provider", lambda *_a, **_k: pane.provider
    )
    monkeypatch.setattr(terminal_service.status_monitor, "get_status", lambda _tid: pane.status)
    return pane


def _typed(pane) -> list[str]:
    return [call.args[2] for call in pane.backend.send_keys.call_args_list]


def _keys(pane) -> list[str]:
    return [call.args[2] for call in pane.backend.send_special_key.call_args_list]


def _refused(reason, message="task", **kwargs) -> str:
    with pytest.raises(TerminalInputBlockedError) as caught:
        terminal_service.dispatch_input(_TID, message, **kwargs)
    assert caught.value.reason == reason
    return str(caught.value)


class TestTheHeaderInCapturedScreens:
    @pytest.mark.parametrize(
        ("name", "agent"),
        [
            ("2_25_idle_output", "developer"),
            ("2_25_multiturn_output", "developer"),
            ("2_35_1_v2_model_effort", "v2ro"),
            ("2_35_1_v3_done_no_shell", "v3ro"),
            ("2_35_1_v3_after_approval_denied", "v3ask"),
            ("2_35_1_v3_thinking_medium", "v3star"),
            ("3_12_1_multiline_capture", "developer"),
            ("3_12_1_tool_turn_capture", "developer"),
            ("3_12_1_narrow_tool_turn_capture", "developer"),
            ("3_14_0_quoted_footer_capture", "developer"),
        ],
    )
    def test_a_healthy_chat_screen_is_readable_at_once(self, pane, name, agent):
        pane.provider._agent_profile = agent
        pane.screens = [_capture(name)]

        pane.provider.check_running_agent()

        assert (pane.reads, pane.sleeps) == (1, [])

    def test_the_start_check_and_this_one_read_the_same_view(self):
        view = read_header(_PLAN, "developer")
        assert (view.agents, view.current, view.plan_mode) == (["Plan"], "Plan", True)
        assert read_header(_PLAN, "Plan").plan_mode is False

    @pytest.mark.parametrize(
        ("name", "agent"),
        [
            ("2_35_1_v3_busy_1", "v3ro"),
            ("2_35_1_v3_palette_slash_menu", "v3ro"),
            ("2_35_1_v3_palette_tools_tab", "v3ro"),
            ("3_14_0_v3_typed_mcp", "v3ro"),
            ("composer_multi_line", "developer"),
            ("composer_wrapped", "developer"),
            ("processing_output", "developer"),
        ],
    )
    def test_kiros_own_parts_below_the_row_do_not_hide_it(self, name, agent):
        view = read_header(_capture(name), agent)
        assert view.current == view.agents[-1]

    def test_every_live_screen_with_a_row_is_readable(self):
        """Not read: two screens where Kiro has ended, and one raw stream, which is no screen."""
        unread = {
            path.stem.removeprefix("kiro_cli_tui_")
            for path in _FIXTURES.glob("kiro_cli*.txt")
            for view in [read_header(path.read_text(encoding="utf-8"), "developer")]
            if view.agents and view.current != view.agents[-1]
        }
        assert unread == {
            "2_35_1_v3_exit_after",
            "2_35_1_v3_quit_after",
            "3_12_1_tool_working_stream",
        }

    @pytest.mark.parametrize("agent", ["reviewer", "developer"])
    @pytest.mark.parametrize("quoted_input", ["", "›  ask a question or describe a task ↵\n"])
    @pytest.mark.parametrize("where", ["above", "below"])
    def test_a_quoted_row_does_not_count_when_the_real_one_is_hidden(
        self, agent, quoted_input, where
    ):
        quote = f"{agent} · auto · ◔ 3%\n{quoted_input}  That is the row.\n"
        screen = quote + _HIDDEN if where == "above" else f"{_HIDDEN}\n{quote}{_RULE}\n Allow?\n"
        view = read_header(screen, "developer")
        assert (view.agents, view.current) == ([agent], None)


class TestTheProviderCheck:
    @pytest.mark.parametrize(
        ("screen", "kind", "observed"),
        [
            (_PLAN, "agent_changed", "Plan"),
            (_chat("reviewer"), "agent_changed", "reviewer"),
            (_HIDDEN, "header_not_found", None),
            ("", "header_not_found", None),
            (_chat("devel…"), "header_not_found", "devel…"),
            (OSError("no pane"), "header_not_found", None),
        ],
        ids=["plan", "other", "dialog", "empty", "elided", "read-failed"],
    )
    def test_a_lasting_problem_refuses_after_four_reads(self, pane, screen, kind, observed):
        pane.screens = [screen]
        with pytest.raises(KiroAgentIdentityError) as caught:
            pane.provider.check_running_agent()
        assert (caught.value.kind, caught.value.observed) == (kind, observed)
        assert pane.reads == 4
        assert sum(pane.sleeps) == 1.5

    @pytest.mark.parametrize("first", [_HIDDEN, _PLAN, OSError("busy")])
    def test_a_short_problem_passes(self, pane, first):
        pane.screens = [first, first, _HEALTHY]
        pane.provider.check_running_agent()
        assert pane.reads == 3

    def test_a_conversation_about_headers_does_not_refuse(self, pane):
        quoted = 'reviewer · auto · ◔ 3%\nagent "developer" not found, using "kiro_default"'
        pane.screens = [_chat("developer", quoted)]
        pane.provider.check_running_agent()

    def test_a_quoted_own_header_does_not_hide_a_change(self, pane):
        pane.screens = [_chat("reviewer", "developer · auto · ◔ 3%")]
        with pytest.raises(KiroAgentIdentityError, match="is now 'reviewer', not 'developer'"):
            pane.provider.check_running_agent()

    def test_hidden_ok_reads_once_and_passes_a_hidden_header(self, pane):
        pane.screens = [_HIDDEN]
        pane.provider.check_running_agent(hidden_ok=True)
        assert (pane.reads, pane.sleeps) == (1, [])

    def test_without_wait_it_reads_once_and_refuses_a_hidden_header(self, pane):
        pane.screens = [_HIDDEN, _HEALTHY]
        with pytest.raises(KiroAgentIdentityError):
            pane.provider.check_running_agent(wait=False)
        assert (pane.reads, pane.sleeps) == (1, [])

    def test_hidden_ok_still_refuses_another_agent(self, pane):
        pane.screens = [_PLAN]
        with pytest.raises(KiroAgentIdentityError, match="is now 'Plan'"):
            pane.provider.check_running_agent(hidden_ok=True)

    @pytest.mark.asyncio
    async def test_on_an_event_loop_it_never_waits(self, pane):
        pane.screens = [_HIDDEN]
        with pytest.raises(KiroAgentIdentityError):
            pane.provider.check_running_agent()
        assert (pane.reads, pane.sleeps) == (1, [])

    @pytest.mark.asyncio
    async def test_in_a_worker_thread_it_does_wait(self, pane):
        pane.screens = [_HIDDEN, _HEALTHY]
        await asyncio.to_thread(pane.provider.check_running_agent)
        assert pane.sleeps == [0.5]


class TestASend:
    def test_the_right_agent_gets_the_message(self, terminal):
        terminal_service.dispatch_input(_TID, "task")
        assert _typed(terminal) == ["task"]

    @pytest.mark.parametrize("orchestration", [None, *OrchestrationType])
    @pytest.mark.parametrize(
        ("screen", "reason", "text"),
        [
            (_PLAN, _CHANGED, "is now 'Plan', not 'developer'"),
            (_HIDDEN, _UNREADABLE, "cannot read which Kiro agent is running"),
        ],
        ids=["plan", "hidden"],
    )
    def test_nothing_is_typed_otherwise(self, terminal, orchestration, screen, reason, text):
        terminal.screens = [screen]

        message = _refused(reason, orchestration_type=orchestration)

        assert text in message
        assert (_typed(terminal), _keys(terminal)) == ([], [])
        # A refused send must not use up the memory block of the first message.
        terminal.memory.assert_not_called()

    def test_the_input_route_is_a_409(self, terminal, client):
        terminal.screens = [_PLAN]
        response = client.post(f"/terminals/{_TID}/input", params={"message": "task"})
        assert response.status_code == 409
        assert "Shift+Tab leaves plan mode" in response.json()["detail"]
        assert _typed(terminal) == []

    @pytest.mark.parametrize("native_status", [False, True], ids=["tmux", "herdr"])
    def test_a_text_from_the_web_page_meets_both_checks(self, terminal, client, native_status):
        """First whether the agent asks something, then which agent runs. Only then it is typed."""
        terminal.backend.supports_event_inbox.return_value = native_status
        params = {"message": "hello", "refuse_if_waiting": True, "allow_failed_turn": True}

        def send():
            return client.post(f"/terminals/{_TID}/input", params=params)

        terminal.screens = [_PLAN]
        terminal.status = TerminalStatus.WAITING_USER_ANSWER
        asking = send()
        assert asking.status_code == 409
        assert asking.json()["detail"]["kind"] == "terminal_waiting_for_answer"

        terminal.status = TerminalStatus.IDLE
        changed = send()
        assert changed.status_code == 409
        assert "is now 'Plan', not 'developer'" in changed.json()["detail"]
        assert (_typed(terminal), _keys(terminal)) == ([], [])

        terminal.screens = [_HEALTHY]
        assert send().status_code == 200
        assert _typed(terminal) == ["hello"]

    @pytest.mark.parametrize("verified", [None, False])
    def test_a_row_without_a_passed_check_is_not_read(self, terminal, verified):
        """An old row (None) stays as it was; an unverified one is refused by the start gate."""
        with database.SessionLocal() as db:
            db.query(database.TerminalModel).filter_by(id=_TID).update(
                {"identity_verified": verified}
            )
            db.commit()
        terminal.screens = [_PLAN]
        if verified is None:
            terminal_service.dispatch_input(_TID, "task")
            assert _typed(terminal) == ["task"]
        else:
            _refused(TerminalInputBlockedReason.INIT_FAILED)
        assert terminal.reads == 0

    def test_a_pane_back_at_its_shell_is_reported_as_that(self, terminal):
        """Waiting for a header that cannot come back would keep a message queued for good."""
        terminal.screens = ["$ "]
        terminal.provider.shell_baseline = "zsh"
        terminal.backend.get_pane_current_command.return_value = "zsh"
        with pytest.raises(ProviderExitedInputBlockedError, match="bare shell"):
            terminal_service.dispatch_input(_TID, "task")

    def test_the_enter_that_submits_a_waiting_task_is_checked_too(self, terminal):
        terminal.screens = [_PLAN]
        with patch.object(terminal_service, "_message_in_composer", return_value=True):
            with pytest.raises(TerminalInputBlockedError) as caught:
                terminal_service.redeliver_dropped_message_with_boundary(
                    _TID, "task", 1, provider=terminal.provider
                )
            assert caught.value.reason == _CHANGED
            assert _keys(terminal) == []

            terminal.screens = [_HEALTHY]
            terminal_service.redeliver_dropped_message_with_boundary(
                _TID, "task", 1, provider=terminal.provider
            )
        assert _keys(terminal) == ["Enter"]

    def test_a_hidden_header_does_not_stop_that_enter(self, terminal):
        """Without it the task could stay in the box, marked as delivered."""
        terminal.screens = [_HIDDEN]
        with (
            patch.object(terminal_service, "_message_in_composer", return_value=True),
            patch.object(
                terminal_service, "_pane_shows_dialog_native_status_missed", return_value=False
            ),
        ):
            terminal_service.redeliver_dropped_message_with_boundary(
                _TID, "task", 1, provider=terminal.provider
            )
        assert (_keys(terminal), terminal.sleeps) == (["Enter"], [])

    def test_only_a_caller_without_a_queue_waits(self, terminal):
        terminal.screens = [_HIDDEN, _HEALTHY]
        terminal_service.dispatch_input(_TID, "task", orchestration_type=OrchestrationType.ASSIGN)
        assert (_typed(terminal), terminal.sleeps) == (["task"], [0.5])


class TestAPersonKeepsControl:
    @pytest.mark.parametrize("screen", [_PLAN, _HIDDEN], ids=["plan", "hidden"])
    @pytest.mark.parametrize("key", ["Escape", "C-c", "Enter", "y"])
    def test_every_key_is_sent(self, terminal, client, screen, key):
        terminal.screens = [screen]
        response = client.post(f"/terminals/{_TID}/key", params={"key": key})
        assert response.status_code == 200
        assert (_keys(terminal), terminal.reads) == ([key], 0)

    @pytest.mark.parametrize("screen", [_PLAN, _HIDDEN], ids=["plan", "hidden"])
    def test_the_exit_command_is_sent(self, terminal, client, screen):
        terminal.screens = [screen]
        assert client.post(f"/terminals/{_TID}/exit").status_code == 200
        assert _typed(terminal) == ["/exit"]

    def test_a_direct_exit_command_goes_out_as_it_is(self, terminal):
        terminal.screens = [_PLAN]
        terminal.memory.side_effect = lambda message, *_a, **_k: f"<cao-memory/>{message}"
        terminal_service.dispatch_input(_TID, "/exit")
        assert _typed(terminal) == ["/exit"]

    @pytest.mark.parametrize(
        "extra",
        [
            {"orchestration_type": OrchestrationType.SEND_MESSAGE, "typed_text": "[late] /exit"},
            {"is_task": True},
            {"redelivery": True},
        ],
        ids=["inbox", "task", "sent-again"],
    )
    def test_the_same_text_in_a_message_or_task_is_not_an_exit(self, terminal, extra):
        terminal.memory.side_effect = lambda message, *_a, **_k: f"<cao-memory/>{message}"
        terminal.screens = [_PLAN]
        _refused(_CHANGED, "/exit", **extra)
        assert _typed(terminal) == []

        terminal.screens = [_HEALTHY]
        terminal_service.dispatch_input(_TID, "/exit", **extra)
        assert _typed(terminal) == [f"<cao-memory/>{extra.get('typed_text', '/exit')}"]

    @pytest.mark.parametrize("screen", [_PLAN, _HIDDEN], ids=["plan", "hidden"])
    def test_the_live_terminal_takes_input(self, terminal, screen):
        """``/ws`` asks only this gate, which does not read the header."""
        terminal.screens = [screen]
        row = database.get_terminal_metadata(_TID)
        assert terminal_service.terminal_input_refusal(_TID, row) is None
        assert terminal.reads == 0

    def test_an_answer_reaches_a_dialog_that_hides_the_header(self, terminal, client):
        """``answer_user_prompt`` and the approval answers post plain text like this."""
        terminal.screens = [_HIDDEN]
        terminal.status = TerminalStatus.WAITING_USER_ANSWER
        response = client.post(f"/terminals/{_TID}/input", params={"message": "y"})
        assert response.status_code == 200
        assert _typed(terminal) == ["y"]

    def test_a_task_is_not_an_answer(self, terminal):
        terminal.screens = [_HIDDEN]
        terminal.status = TerminalStatus.WAITING_USER_ANSWER
        with patch.object(
            terminal_service, "_dialog_blocks_orchestrated_input", return_value=False
        ):
            _refused(_UNREADABLE, orchestration_type=OrchestrationType.ASSIGN)
        assert _typed(terminal) == []

    @pytest.mark.parametrize("extra", [{"is_task": True}, {"redelivery": True}])
    def test_a_task_without_a_type_is_not_an_answer_either(self, terminal, extra):
        terminal.screens = [_HIDDEN]
        terminal.status = TerminalStatus.WAITING_USER_ANSWER
        _refused(_UNREADABLE, **extra)
        assert _typed(terminal) == []

    def test_every_untyped_task_caller_says_that_it_sends_a_task(self):
        services = Path(terminal_service.__file__).parent
        for name, calls in {"agent_step": 2, "flow_service": 1, "memory_service": 1}.items():
            tree = ast.parse((services / f"{name}.py").read_text(encoding="utf-8"))
            sends = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and any(
                    getattr(part, "attr", getattr(part, "id", None)) == "send_input"
                    for part in [node.func, *node.args]
                )
            ]
            assert len(sends) == calls, name
            for send in sends:
                assert "is_task" in [keyword.arg for keyword in send.keywords], name


class TestTheInbox:
    @pytest.fixture(autouse=True)
    def _no_confirmation(self, monkeypatch):
        monkeypatch.setattr(inbox_service, "INBOX_SUBMIT_CONFIRMATION", False)

    @staticmethod
    def _status(message_id):
        return database.get_inbox_message(message_id).status

    def test_a_hidden_header_keeps_the_message_for_later(self, terminal):
        queued = database.create_inbox_message("abcd1234", _TID, "hello")
        terminal.screens = [_HIDDEN]
        service = inbox_service.InboxService()

        assert service.deliver_pending(_TID) == inbox_service.DELIVERY_DEFERRED
        # One read and no wait: the receiver's lock is held, and the message is queued.
        assert (terminal.reads, terminal.sleeps) == (1, [])
        assert self._status(queued.id) == MessageStatus.PENDING
        assert _typed(terminal) == []

        terminal.screens = [_HEALTHY]
        assert service.deliver_pending(_TID) == 1
        assert self._status(queued.id) == MessageStatus.DELIVERED
        assert _typed(terminal) == ["hello"]

    @pytest.mark.parametrize("text", ["hello", "/exit"])
    def test_another_agent_fails_the_message_with_the_reason(self, terminal, text):
        queued = database.create_inbox_message("abcd1234", _TID, text)
        terminal.screens = [_PLAN]
        reports = []

        inbox_service.InboxService().deliver_pending(
            _TID, on_outcome=lambda *report: reports.append(report)
        )

        assert self._status(queued.id) == MessageStatus.FAILED
        assert _typed(terminal) == []
        assert "agent_changed" in str(reports) or "is now 'Plan'" in str(reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [_CHANGED, _UNREADABLE])
async def test_a_refused_first_task_is_not_reported_as_an_open_prompt(reason, caplog):
    provider = AsyncMock()
    provider.initialize.return_value = True
    provider.shell_baseline = None
    provider.requires_execution_evidence = False
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    refusal = TerminalInputBlockedError("the header says why", reason=reason)
    ts = terminal_service
    with (
        patch.object(ts, "get_terminal_metadata", return_value={"caller_id": None}),
        patch.object(ts, "get_backend", return_value=backend),
        patch.object(ts, "dispatch_input", side_effect=refusal),
        patch.object(ts, "_clear_deferred_init_external_owner", new_callable=AsyncMock),
        patch.object(ts, "update_terminal_shell_command"),
        patch.object(ts, "_persist_initial_delivery") as persist,
        patch.object(ts, "_notify_caller_of_deferred_failure") as notify,
    ):
        before = set(ts._deferred_init_tasks)
        ts._schedule_deferred_init(provider, _TID, "task", OrchestrationType.ASSIGN, None)
        (task,) = set(ts._deferred_init_tasks) - before
        await task
    assert persist.call_args.kwargs["kind"] == reason.value
    (logged,) = [r.getMessage() for r in caplog.records if "refused input" in r.getMessage()]
    assert reason.value in logged and "answer_user_prompt" not in logged
    assert notify.call_args.kwargs["delete_worker"] is False
    for text in (persist.call_args.kwargs["message"], notify.call_args.args[1]):
        assert text == "The first task was refused (task not yet delivered). the header says why"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("screen", "in_composer", "reason", "why"),
    [
        (_PLAN, True, _CHANGED, "another Kiro agent, 'Plan' and not 'developer'."),
        (_PLAN, None, _CHANGED, "another Kiro agent, 'Plan' and not 'developer'."),
        (_HIDDEN, None, _UNREADABLE, "CAO cannot read which Kiro agent is running."),
    ],
    ids=["changed-at-enter", "changed-at-resend", "hidden-at-resend"],
)
async def test_a_refused_retry_says_the_first_task_was_typed(
    terminal, monkeypatch, screen, in_composer, reason, why
):
    """The task is in the pane, so "did not type … send again" could run it twice."""
    ts = terminal_service

    async def no_start(*_args, **_kwargs):
        terminal.screens = [screen]
        return False

    persist, notify = MagicMock(), MagicMock()
    monkeypatch.setattr(terminal.provider, "initialize", AsyncMock(return_value=True))
    monkeypatch.setattr(ts, "_record_kiro_identity_verified", AsyncMock())
    monkeypatch.setattr(ts, "_audit_kiro_attestation", AsyncMock())
    monkeypatch.setattr(ts, "_wait_for_post_dispatch_start", no_start)
    monkeypatch.setattr(ts, "_worker_is_started_direct", lambda *_a, **_k: False)
    monkeypatch.setattr(ts, "_message_in_composer", lambda *_a, **_k: in_composer)
    monkeypatch.setattr(ts, "_clear_deferred_init_external_owner", AsyncMock())
    monkeypatch.setattr(ts, "_persist_initial_delivery", persist)
    monkeypatch.setattr(ts, "_notify_caller_of_deferred_failure", notify)

    await ts._schedule_deferred_init(
        terminal.provider, _TID, "task", OrchestrationType.ASSIGN, None
    )

    assert (_typed(terminal), _keys(terminal)) == (["task"], [])
    assert persist.call_args.kwargs["kind"] == reason.value
    assert persist.call_args.kwargs["typed"] is True
    assert notify.call_args.kwargs["delete_worker"] is False
    for text in (persist.call_args.kwargs["message"], notify.call_args.args[1]):
        assert "was typed into worker" in text and why in text
        assert "Check the input box and the worker's output before you send the task" in text
        assert "did not type" not in text and "then send again" not in text
