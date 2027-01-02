"""A person's send reaches a CLI that still runs after its own failed turn (#2132).

ERROR means either that the CLI may have exited or that its last turn failed. The guards in
``dispatch_input`` accept the second only when the caller asks for it, the provider reported
the failed turn and the pane's foreground process is the CLI. Only the web dashboard asks, with
``POST /terminals/{id}/input?allow_failed_turn=true``. Every other ERROR is refused (#1018).
"""

import asyncio
import inspect
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.models.inbox import InboxMessage, MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    ProviderExitedInputBlockedError,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.providers import omp, vibe_cli
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.providers.vibe_cli import VibeCliProvider
from cli_agent_orchestrator.services import agent_step, inbox_service, terminal_service
from cli_agent_orchestrator.services.agent_step import StepExecutionError
from cli_agent_orchestrator.services.inbox_service import DELIVERY_DEFERRED, InboxService
from cli_agent_orchestrator.services.status_monitor import StatusMonitor

FIXTURES = Path(__file__).parents[1] / "providers" / "fixtures"
TID = "abcd1234"
ERROR = TerminalStatus.ERROR
REFUSED = r"provider is in ERROR state \(provider process may have exited\)"
CASES = [
    pytest.param(OmpProvider, "omp", id="omp"),
    pytest.param(VibeCliProvider, "vibe", id="vibe"),
    pytest.param(VibeCliProvider, "vibe-rs", id="vibe-rs"),
]


APPS = {OmpProvider: "omp", VibeCliProvider: "vibe"}
PROVIDERS = [pytest.param(cls, id=app) for cls, app in APPS.items()]


def report(state: str, app: str) -> str:
    """Return an OSC 7501 report of ``state`` with ``app`` as its sender."""
    return f"\x1b]7501;state={state}:app={app}\x1b\\"


@pytest.fixture
def client():
    """The API with a host header that its security middleware accepts."""
    app.state.plugin_registry = PluginRegistry()
    return TestClient(app, base_url="http://localhost")


def reports(world, *states: str) -> None:
    """Feed the CLI's own reports of ``states``, one chunk each."""
    for state in states:
        world.monitor._process_chunk(TID, report(state, APPS[type(world.provider)]))


def send(message: str = "next task") -> int:
    """Send as the web dashboard does."""
    return terminal_service.dispatch_input(TID, message, allow_failed_turn=True)


@pytest.fixture
def make_world(monkeypatch, tmp_path):
    """Return a factory for a terminal whose CLI just reported a failed turn."""

    def make(provider_cls, foreground, failed_turn=True):
        monkeypatch.setattr(vibe_cli, "LOG_DIR", tmp_path)
        monkeypatch.setattr(BaseProvider, "_resolve_native_status", lambda *_: None)
        monitor = StatusMonitor()
        provider = provider_cls(TID, "cao-session", "window-0")
        provider.shell_baseline = "zsh"
        provider._initialized = True
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        backend.get_history.return_value = ""
        backend.get_pane_current_command.return_value = foreground
        monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
        monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _id: provider)
        for module in (terminal_service, agent_step, inbox_service):
            monkeypatch.setattr(module, "status_monitor", monitor)
        metadata = {"tmux_session": "cao-session", "tmux_window": "window-0"}
        monkeypatch.setattr(terminal_service, "get_terminal_metadata", lambda _id: dict(metadata))
        monkeypatch.setattr(terminal_service, "inject_memory_context", lambda text, *_: text)
        monkeypatch.setattr(terminal_service, "update_last_active", lambda _id: None)
        world = SimpleNamespace(monitor=monitor, provider=provider, backend=backend)
        if failed_turn:
            reports(world, "idle")
            terminal_service.dispatch_input(TID, "first task")
            reports(world, "working", "error")
            assert monitor.get_status(TID) == ERROR
            assert provider.error_is_failed_turn is True
            backend.send_keys.reset_mock()
        return world

    return make


def assert_refused(world, **kwargs):
    """A send is refused with the error of today, and nothing is typed."""
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED) as refused:
        terminal_service.dispatch_input(TID, "next task", **{"allow_failed_turn": True, **kwargs})
    assert refused.value.reason == TerminalInputBlockedReason.PROVIDER_ERROR
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
def test_send_after_a_failed_turn_is_typed_and_its_turn_is_read(
    make_world, provider_cls, foreground
):
    """The send is typed once, and the ERROR latch gives way to the new turn's status."""
    world = make_world(provider_cls, foreground)

    boundary = send()

    world.backend.send_keys.assert_called_once()
    assert world.backend.send_keys.call_args.args[2] == "next task"
    # A caller that waits for this message must not take the last turn's ERROR as its own.
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    assert world.monitor.status_observation(TID).output_generation <= boundary
    reports(world, "working")
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    world.monitor._process_chunk(TID, "the answer\r\n")
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED
    # The completion is evidence for this send, not a re-read of an earlier screen.
    assert world.monitor.status_observation(TID).output_generation > boundary


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
def test_second_failed_turn_still_fails_fast(make_world, provider_cls, foreground):
    """The new turn's own ``error`` ends a waiting step at once, as a first ERROR does."""
    world = make_world(provider_cls, foreground)
    send()
    reports(world, "working", "error")

    with pytest.raises(StepExecutionError) as failed:
        asyncio.run(agent_step._wait_for_completion(TID, timeout=0))
    assert failed.value.kind == "error"


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
def test_status_poll_during_the_send_does_not_read_the_failed_turn(
    make_world, monkeypatch, provider_cls, foreground
):
    """A poll between the arm and the write keeps PROCESSING and the wait for the new turn."""
    world = make_world(provider_cls, foreground)
    notify = world.monitor.notify_input_sent
    polls = []

    def notify_then_poll(terminal_id, **kwargs):
        notify(terminal_id, **kwargs)
        polls.append(world.monitor.get_status(terminal_id))

    monkeypatch.setattr(world.monitor, "notify_input_sent", notify_then_poll)
    send()
    assert polls == [TerminalStatus.PROCESSING]
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("foreground", ["zsh", "bash", "", None, "vim", MagicMock()])
def test_refused_unless_the_foreground_is_the_cli(make_world, provider_cls, foreground):
    """The launch shell, another shell, no answer and an unknown program all refuse."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.backend.get_pane_current_command.return_value = foreground
    assert_refused(world)


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
@pytest.mark.parametrize(
    ("in_front", "key_sent", "text_sent"),
    [("the CLI", True, True), ("zsh", False, False), ("vim", True, False)],
)
def test_keys_and_text_follow_their_own_rules_after_a_failed_turn(
    make_world, provider_cls, foreground, in_front, key_sent, text_sent
):
    """In ERROR, only the launch shell refuses a key (#2166); text needs the CLI (#2132)."""
    world = make_world(provider_cls, foreground)
    if in_front != "the CLI":
        world.backend.get_pane_current_command.return_value = in_front

    if key_sent:
        assert terminal_service.send_special_key(TID, "Enter") is True
        world.backend.send_special_key.assert_called_once_with("cao-session", "window-0", "Enter")
    else:
        with pytest.raises(ProviderExitedInputBlockedError, match=r"bare shell \(zsh\)"):
            terminal_service.send_special_key(TID, "Enter")
        world.backend.send_special_key.assert_not_called()
    # The key changes neither the status nor the failed-turn signal that the text needs.
    assert world.monitor.get_status(TID) == ERROR

    if text_sent:
        send()
        world.backend.send_keys.assert_called_once()
    else:
        assert_refused(world)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("failure", [RuntimeError("tmux gone"), TimeoutError("tmux hung")])
def test_refused_when_the_foreground_check_fails(make_world, provider_cls, failure):
    """A lookup that raises or times out is no proof that the CLI runs."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.backend.get_pane_current_command.side_effect = failure
    assert_refused(world)


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
@pytest.mark.parametrize("later", ["zsh", None, RuntimeError("tmux gone")])
def test_refused_when_the_cli_exits_before_the_write(make_world, provider_cls, foreground, later):
    """The check just before the write is as strict as the first one."""
    world = make_world(provider_cls, foreground)
    seen = iter([foreground])

    def probe(*_args):
        value = next(seen, later)
        if isinstance(value, Exception):
            raise value
        return value

    world.backend.get_pane_current_command.side_effect = probe
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        send()
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("status", [ERROR, TerminalStatus.IDLE, TerminalStatus.PROCESSING])
def test_the_last_foreground_read_must_be_the_cli(make_world, monkeypatch, provider_cls, status):
    """Another program that takes the pane between the guards gets no text (vim is no shell)."""
    world = make_world(provider_cls, APPS[provider_cls])
    seen = []

    def probe(*_args):
        seen.append(APPS[provider_cls] if not seen else "vim")
        # A report or another send can move the status off ERROR between the guards.
        monkeypatch.setattr(world.monitor, "get_status", lambda _id: status)
        return seen[-1]

    world.backend.get_pane_current_command.side_effect = probe
    # Once the status has left ERROR, the refusal names the real reason.
    reason = REFUSED if status == ERROR else "left ERROR, but its foreground process"
    with pytest.raises(ProviderExitedInputBlockedError, match=reason):
        send()
    assert seen == [APPS[provider_cls], "vim"]
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_send_passes_when_a_report_lifts_error_between_the_guards(
    make_world, monkeypatch, provider_cls
):
    """The status left ERROR after the first guard and the CLI still runs: a normal send."""
    world = make_world(provider_cls, APPS[provider_cls])
    retry = MagicMock()
    monkeypatch.setattr(world.provider, "mark_failed_turn_retry", retry)
    seen = []

    def report_then_inject(text, *_args):
        # ``dispatch_input`` adds the memory context after the first guard and before the second.
        seen.append(world.monitor.get_status(TID))
        reports(world, "done")
        seen.append(world.monitor.get_status(TID))
        return text

    monkeypatch.setattr(terminal_service, "inject_memory_context", report_then_inject)
    send()
    assert seen == [ERROR, TerminalStatus.COMPLETED]
    world.backend.send_keys.assert_called_once()
    assert world.backend.send_keys.call_args.args[2] == "next task"
    # The last report is not a failed turn's, so no wait for a retried turn starts.
    retry.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_no_other_foreground_read_follows_the_exact_one(make_world, provider_cls):
    """The exact check is the last read before the write, so no weaker one can replace it."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.backend.get_pane_current_command.reset_mock()
    send()
    world.backend.send_keys.assert_called_once()
    # One read in each guard. The monitor reads none: ERROR is cached.
    assert world.backend.get_pane_current_command.call_count == 2


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_an_unlisted_foreground_is_logged_but_not_returned(
    make_world, client, caplog, provider_cls
):
    """The log says which program was in front; the response does not."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.backend.get_pane_current_command.return_value = "secret-tool"
    with caplog.at_level(logging.INFO, logger=terminal_service.logger.name):
        response = client.post(
            f"/terminals/{TID}/input", params={"message": "next task", "allow_failed_turn": True}
        )
    assert response.status_code == 409
    assert "secret-tool" not in response.text
    logged = [r.getMessage() for r in caplog.records if "secret-tool" in r.getMessage()]
    assert len(logged) == 1
    assert str(sorted(provider_cls.foreground_commands)) in logged[0]


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
def test_refused_when_the_launch_process_has_the_cli_name(make_world, provider_cls, foreground):
    """A foreground equal to the pre-launch baseline is an exit, whatever its name."""
    world = make_world(provider_cls, foreground)
    world.provider.shell_baseline = foreground
    assert_refused(world)


def test_default_signal_refuses_with_the_cli_in_front(make_world, monkeypatch):
    """Without the provider's word, a live foreground process alone does not open the guard."""
    world = make_world(OmpProvider, "omp")
    monkeypatch.setattr(OmpProvider, "error_is_failed_turn", BaseProvider.error_is_failed_turn)
    assert_refused(world)


def test_vibe_message_that_started_no_turn_is_not_a_failed_turn(make_world, monkeypatch):
    """Vibe's 15 s ERROR is CAO's own timeout, and the text may still be in the input box."""
    world = make_world(VibeCliProvider, "vibe")
    send()
    world.backend.send_keys.reset_mock()
    monkeypatch.setattr(vibe_cli, "_AWAITING_TURN_TIMEOUT_S", 0.0)
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


@pytest.mark.parametrize(("provider_cls", "foreground"), CASES)
def test_inbox_does_not_deliver_after_a_failed_turn(
    make_world, monkeypatch, provider_cls, foreground
):
    """The inbox defers on ERROR, and a turn that fails after its status read is refused too."""
    world = make_world(provider_cls, foreground)
    message = InboxMessage(
        id=1,
        sender_id="peer",
        receiver_id=TID,
        message="queued",
        status=MessageStatus.PENDING,
        created_at=datetime.now(),
    )
    update = MagicMock()
    monkeypatch.setattr(inbox_service, "get_pending_messages", lambda *_a, **_k: [message])
    monkeypatch.setattr(inbox_service, "update_message_status", update)
    assert InboxService().deliver_pending(TID) == DELIVERY_DEFERRED
    update.assert_not_called()

    stale = MagicMock()
    stale.get_status.return_value = TerminalStatus.IDLE
    monkeypatch.setattr(inbox_service, "status_monitor", stale)
    InboxService().deliver_pending(TID)
    assert update.call_args.args[:2] == (1, MessageStatus.FAILED)
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_failed_first_task_is_not_typed_again(make_world, provider_cls):
    """The first-task recovery stays refused on ERROR, so the task runs once."""
    world = make_world(provider_cls, APPS[provider_cls])
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        terminal_service.redeliver_dropped_message(
            TID, "first task", 1, world.provider, orchestration_type=OrchestrationType.ASSIGN
        )
    world.backend.send_keys.assert_not_called()


# -- Who may send -------------------------------------------------------------


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("entry", ["dispatch_input", "send_input"])
@pytest.mark.parametrize("orchestration_type", [None, *OrchestrationType])
def test_a_caller_that_does_not_ask_is_refused(make_world, provider_cls, entry, orchestration_type):
    """The exception is opt-in: agent steps, flows, the inbox and first tasks do not ask."""
    world = make_world(provider_cls, APPS[provider_cls])
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        getattr(terminal_service, entry)(TID, "next task", orchestration_type=orchestration_type)
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_send_input_forwards_the_opt_in(make_world, provider_cls):
    """``send_input`` takes the same opt-in as ``dispatch_input``."""
    world = make_world(provider_cls, APPS[provider_cls])
    assert terminal_service.send_input(TID, "next task", allow_failed_turn=True) is True
    world.backend.send_keys.assert_called_once()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("flag", [1, "yes", MagicMock()])
def test_a_truthy_flag_that_is_not_true_is_refused(make_world, provider_cls, flag):
    """Only a literal True asks for the exception."""
    assert_refused(make_world(provider_cls, APPS[provider_cls]), allow_failed_turn=flag)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("orchestration_type", list(OrchestrationType))
def test_the_flag_has_no_effect_with_a_type(make_world, provider_cls, orchestration_type):
    """The service enforces the rule too, for a caller that does not come through the route."""
    world = make_world(provider_cls, APPS[provider_cls])
    assert_refused(world, orchestration_type=orchestration_type)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_the_flag_has_no_effect_for_a_task(make_world, provider_cls):
    """A task without a type (a flow, a workflow step) is not a person's send either."""
    assert_refused(make_world(provider_cls, APPS[provider_cls]), is_task=True)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("agent_changed", TerminalInputBlockedReason.AGENT_CHANGED),
        ("header_not_found", TerminalInputBlockedReason.IDENTITY_PENDING),
    ],
)
def test_the_agent_check_still_runs_and_its_refusal_is_no_retry(
    make_world, monkeypatch, provider_cls, kind, reason
):
    """The flag does not skip the check of #1135, and a send it refuses starts no turn."""
    world = make_world(provider_cls, APPS[provider_cls])
    row = {"tmux_session": "cao-session", "tmux_window": "window-0", "identity_verified": True}
    monkeypatch.setattr(terminal_service, "get_terminal_metadata", lambda _id: dict(row))
    check = MagicMock(side_effect=KiroAgentIdentityError(kind, "developer", "not it"))
    monkeypatch.setattr(world.provider, "check_running_agent", check)
    marked = MagicMock(wraps=world.provider.mark_failed_turn_retry)
    monkeypatch.setattr(world.provider, "mark_failed_turn_retry", marked)

    with pytest.raises(TerminalInputBlockedError) as refused:
        send()
    assert refused.value.reason == reason
    check.assert_called_once_with(wait=True, hidden_ok=False)
    world.backend.send_keys.assert_not_called()
    marked.assert_not_called()
    assert world.monitor.get_status(TID) == ERROR
    assert world.provider.error_is_failed_turn is True

    check.side_effect = None
    send()
    world.backend.send_keys.assert_called_once()
    marked.assert_called_once_with()
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING


def test_dispatch_input_takes_the_flag_only_by_name():
    """A positional argument must not be read as the flag."""
    flag = inspect.signature(terminal_service.dispatch_input).parameters["allow_failed_turn"]
    assert flag.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_last_check_refuses_by_default(make_world):
    """The recovery that will not paste again calls it without the flag."""
    world = make_world(OmpProvider, "omp")
    metadata = {"tmux_session": "cao-session", "tmux_window": "window-0"}
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        terminal_service._refuse_if_provider_gone(TID, world.provider, metadata)


@pytest.mark.parametrize("flag", [1, "yes", MagicMock()])
def test_the_last_check_needs_a_literal_true_too(make_world, flag):
    """The guard just before the write reads the flag as strictly as the first one."""
    world = make_world(OmpProvider, "omp")
    metadata = {"tmux_session": "cao-session", "tmux_window": "window-0"}
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        terminal_service._refuse_if_provider_gone(TID, world.provider, metadata, flag)
    assert terminal_service._refuse_if_provider_gone(TID, world.provider, metadata, True) is True


def test_send_input_takes_no_seventh_positional_argument(make_world):
    """A memory block passed by position must not be read as the flag."""
    world = make_world(OmpProvider, "omp")
    with pytest.raises(TypeError):
        terminal_service.send_input(TID, "next task", None, None, None, False, True)
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("failed_turn", [True, False])
def test_a_redelivery_cannot_ask(make_world, provider_cls, failed_turn):
    """CAO's own re-send of a task is never a person's retry, whatever the status."""
    world = make_world(provider_cls, APPS[provider_cls], failed_turn=failed_turn)
    with pytest.raises(ValueError, match="redelivery") as refused:
        terminal_service.dispatch_input(TID, "task", redelivery=True, allow_failed_turn=True)
    # A first task that fails with any other type is reported as possibly typed (#882).
    assert terminal_service._dispatch_may_have_written(refused.value) is False
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("refuse_if_waiting", [False, True])
@pytest.mark.parametrize("asks", [None, False, True])
@pytest.mark.parametrize("orchestration_type", [None, *OrchestrationType])
def test_input_route_allows_only_an_untagged_request_that_asks(
    make_world, client, provider_cls, refuse_if_waiting, asks, orchestration_type
):
    """An untagged request alone is refused, and so is one that asks with a type."""
    world = make_world(provider_cls, APPS[provider_cls])
    params = {"message": "next task", "refuse_if_waiting": refuse_if_waiting}
    if asks is not None:
        params["allow_failed_turn"] = asks
    if orchestration_type is not None:
        params["orchestration_type"] = orchestration_type.value
    response = client.post(f"/terminals/{TID}/input", params=params)
    if asks and orchestration_type is None:
        assert response.status_code == 200
        world.backend.send_keys.assert_called_once()
    else:
        assert response.status_code == 409
        assert "ERROR state" in response.json()["detail"]
        world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("sender_id", ["abcd9999", ""])
def test_input_route_drops_the_flag_for_a_sender(make_world, client, provider_cls, sender_id):
    """``answer_user_prompt`` sends a sender and no type: that is an agent."""
    world = make_world(provider_cls, APPS[provider_cls])
    params = {"message": "next task", "allow_failed_turn": True, "sender_id": sender_id}
    response = client.post(f"/terminals/{TID}/input", params=params)
    assert response.status_code == 409
    world.backend.send_keys.assert_not_called()


def test_only_the_dashboard_asks():
    """No other client, example, script or skill sets the parameter or passes the argument."""
    root = Path(__file__).parents[2]
    skipped = {"node_modules", "out", "test", "tests", "docs", "changelog.d", "web_ui"}
    skipped |= {"build", "dist", "target", "venv", "work", "apps_static", "__pycache__"}
    kinds = {".py", ".pyi", ".ts", ".tsx", ".mts", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".sh"}
    kinds |= {".md", ".json", ".html", ".toml", ".yaml", ".yml", ".tmpl", ".snippet"}
    sets_it = re.compile(r"""allow_failed_turn(?:\s*[=:]|["']\s*[,:\]])""")
    users = set()
    for folder, names, files in os.walk(root):
        here = Path(folder)
        names[:] = [n for n in names if n not in skipped and (n == ".github" or n[0] != ".")]
        for path in (here / name for name in files):
            if path.suffix not in kinds or (here == root and path.suffix == ".md"):
                continue
            if sets_it.search(path.read_text(encoding="utf-8", errors="ignore")):
                users.add(path.relative_to(root).as_posix())
    assert users == {
        "src/cli_agent_orchestrator/api/main.py",
        "src/cli_agent_orchestrator/services/terminal_service.py",
        "web/e2e/phone.spec.ts",
        "web/src/api.ts",
    }


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_exit_command_is_refused_after_a_failed_turn(make_world, provider_cls):
    """CAO's own ``/exit`` is refused in ERROR, as before."""
    world = make_world(provider_cls, APPS[provider_cls])
    with pytest.raises(ProviderExitedInputBlockedError, match=REFUSED):
        terminal_service.exit_terminal_cli(TID)
    world.backend.send_keys.assert_not_called()


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_bare_enter_recovery_presses_enter_in_error(make_world, monkeypatch, provider_cls):
    """A swallowed Enter reads ERROR on Vibe; refusing here would tear down a live worker."""
    world = make_world(provider_cls, APPS[provider_cls])
    monkeypatch.setattr(terminal_service, "_message_in_composer", lambda *_a, **_k: True)
    terminal_service.redeliver_dropped_message(TID, "first task", 1, world.provider)
    world.backend.send_special_key.assert_called_once_with("cao-session", "window-0", "Enter")
    world.backend.send_keys.assert_not_called()


# -- Which process ------------------------------------------------------------


def test_foreground_allowlists_are_exact():
    """No general runtime or interpreter: only names that are the CLI itself."""
    listed = {
        p.value: ProviderManager.provider_class(p.value).foreground_commands for p in ProviderType
    }
    assert {name: names for name, names in listed.items() if names} == {
        "omp": frozenset({"omp"}),
        "vibe": frozenset({"vibe", "vibe-rs"}),
    }


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize(
    "variant",
    ["/usr/bin/{}", "{} ", " {}", "{}-x", "UPPER", "OTHER", "bun", "node", "python3", "sh"],
)
def test_foreground_name_is_matched_exactly(make_world, provider_cls, variant):
    """A path, another case, padding, the other CLI and general runtimes are not the CLI."""
    own = APPS[provider_cls]
    other = next(app for app in APPS.values() if app != own)
    name = {"UPPER": own.upper(), "OTHER": other}.get(variant, variant.format(own))
    world = make_world(provider_cls, own)
    world.backend.get_pane_current_command.return_value = name
    assert_refused(world)


# -- Which ERROR --------------------------------------------------------------


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_an_exit_ends_the_failed_turn_signal(make_world, provider_cls):
    """After CAO saw the shell, a process with the CLI's name does not reopen the guard."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.backend.get_pane_current_command.return_value = "zsh"
    world.monitor._process_chunk(TID, "user@host % ")
    assert world.provider.error_is_failed_turn is False
    world.backend.get_pane_current_command.return_value = APPS[provider_cls]
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)

    reports(world, "error")  # a new CLI's own report counts again
    assert world.provider.error_is_failed_turn is True


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_one_poll_at_the_shell_keeps_the_last_report(make_world, provider_cls):
    """A suspend and resume does not lose the status: the CLI sends each report only once."""
    world = make_world(provider_cls, APPS[provider_cls], failed_turn=False)
    reports(world, "idle")
    terminal_service.dispatch_input(TID, "first task")
    reports(world, "working", "done")
    statuses = [world.provider.get_status("")]
    for foreground in ("zsh", APPS[provider_cls]):
        world.backend.get_pane_current_command.return_value = foreground
        statuses.append(world.provider.get_status(""))
    assert statuses == [TerminalStatus.COMPLETED, ERROR, TerminalStatus.COMPLETED]


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize(
    ("states", "signal"), [(("error", "done"), False), (("done", "error"), True)]
)
def test_the_last_report_in_a_chunk_is_the_signal(make_world, provider_cls, states, signal):
    """A chunk can hold several reports; only the newest says how the last turn ended."""
    world = make_world(provider_cls, APPS[provider_cls])
    app_name = APPS[provider_cls]
    world.monitor._process_chunk(TID, "".join(report(state, app_name) for state in states))
    assert world.provider.error_is_failed_turn is signal


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_cleanup_ends_the_failed_turn_signal(make_world, provider_cls):
    """A cleaned-up provider keeps no word about a CLI that is gone."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.provider.cleanup()
    assert world.provider.error_is_failed_turn is False


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize("when", ["startup", "cleanup"])
def test_an_exit_that_is_not_looked_for_leaves_no_signal(
    make_world, monkeypatch, provider_cls, when
):
    """No status read checks for the shell then, so an ``error`` report must not count."""
    world = make_world(provider_cls, APPS[provider_cls], failed_turn=False)
    if when == "startup":
        world.provider._initialized = False
    else:
        # Vibe keeps the terminal when its directory cannot be deleted.
        failing = MagicMock(side_effect=OSError("busy"))
        monkeypatch.setattr(f"{provider_cls.__module__}.shutil.rmtree", failing)
        world.provider.cleanup()
    reports(world, "idle", "error")
    world.backend.get_pane_current_command.return_value = "zsh"
    world.monitor.get_status(TID)
    world.backend.get_pane_current_command.return_value = APPS[provider_cls]
    world.provider._initialized = True
    assert world.provider.error_is_failed_turn is False
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


@pytest.mark.parametrize("baseline", [None, "zsh"])
def test_vibe_error_restored_from_the_log_is_refused(make_world, tmp_path, baseline):
    """A rebuilt provider's ERROR comes from an old log line, not from the CLI in the pane."""
    world = make_world(VibeCliProvider, "vibe", failed_turn=False)
    world.provider.shell_baseline = baseline
    world.provider._initialized = baseline is not None
    (tmp_path / "terminal").mkdir()
    (tmp_path / "terminal" / f"{TID}.log").write_text(report("error", "vibe"), encoding="utf-8")
    world.monitor._process_chunk(TID, "redraw")
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
def test_a_provider_without_a_baseline_is_refused(make_world, provider_cls):
    """Without the pre-launch shell's name CAO cannot tell an exit, so it does not allow."""
    world = make_world(provider_cls, APPS[provider_cls])
    world.provider.shell_baseline = None
    assert_refused(world)


@pytest.mark.parametrize("provider_cls", PROVIDERS)
@pytest.mark.parametrize(
    "fields",
    [":app=evil", "", ":app=OWN-evil", ":msg=app=OWN", ":app=OWN:app=evil", ":app=evil:app=OWN"],
)
def test_an_error_report_from_another_app_is_refused(make_world, provider_cls, fields):
    """The status still reads ERROR, but only the CLI's own report opens the guard."""
    world = make_world(provider_cls, APPS[provider_cls], failed_turn=False)
    reports(world, "idle", "working")
    forged = f"\x1b]7501;state=error{fields.replace('OWN', APPS[provider_cls])}\x1b\\"
    world.monitor._process_chunk(TID, forged)
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


@pytest.mark.parametrize(
    "provider_type", [p for p in ProviderType if p not in (ProviderType.OMP, ProviderType.VIBE)]
)
def test_other_providers_are_refused_in_error(make_world, monkeypatch, provider_type):
    """Kiro and the rest never report a failed turn: ERROR refuses even with the CLI in front."""
    world = make_world(OmpProvider, "omp")
    provider_cls = ProviderManager.provider_class(provider_type.value)
    try:
        provider = provider_cls(TID, "cao-session", "window-0")
    except TypeError:
        provider = provider_cls(TID, "cao-session", "window-0", "developer")
    provider.shell_baseline = "zsh"
    monkeypatch.setattr(provider_cls, "foreground_commands", frozenset({"omp"}))
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _id: provider)
    assert_refused(world)


@pytest.mark.parametrize("signal", [1, "yes", MagicMock()])
def test_a_truthy_signal_that_is_not_true_is_refused(make_world, monkeypatch, signal):
    """Only a literal True opens the guard, so a stub or a mock provider cannot."""
    world = make_world(OmpProvider, "omp")
    provider = MagicMock(error_is_failed_turn=signal, foreground_commands=frozenset({"omp"}))
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _id: provider)
    assert_refused(world)


def test_omp_error_frame_without_a_report_is_refused(make_world):
    """OMP's drawn "No model selected" reads ERROR, but the agent reported no failed turn."""
    world = make_world(OmpProvider, "omp", failed_turn=False)
    frame = (FIXTURES / "omp_error.txt").read_text(encoding="utf-8")
    world.monitor._process_chunk(TID, frame.replace("\n", "\r\n"))
    assert world.provider._program_status is None
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


# -- OMP's bounded wait after an allowed send ----------------------------------


@pytest.fixture
def omp_retry(make_world, monkeypatch):
    """An OMP terminal just after an allowed send, and a clock that the test can advance."""
    clock = [100.0]
    monkeypatch.setattr(omp, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    world = make_world(OmpProvider, "omp")
    send()
    world.backend.send_keys.reset_mock()
    return world, clock


@pytest.mark.parametrize("chunk", [None, "next task", report("idle", "omp")])
def test_omp_send_that_starts_no_turn_reads_error_in_the_end(omp_retry, chunk):
    """A swallowed paste is bounded, also on a silent pane, and is not a failed turn."""
    world, clock = omp_retry
    if chunk is not None:
        world.monitor._process_chunk(TID, chunk)
    clock[0] += 14.9
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    clock[0] += 0.1
    assert world.monitor.get_status(TID) == ERROR
    assert_refused(world)


def test_omp_retried_turn_that_fails_without_working_reads_error_at_once(omp_retry):
    """The new ``error`` is the retried turn's own, so it neither waits nor blocks a new send."""
    world, _ = omp_retry
    reports(world, "error")
    assert world.monitor.get_status(TID) == ERROR
    assert world.provider.error_is_failed_turn is True


def test_omp_retried_turn_that_asks_before_working_reads_waiting(omp_retry):
    """A ``blocked`` report is not hidden by the wait for the turn."""
    world, _ = omp_retry
    reports(world, "blocked")
    assert world.monitor.get_status(TID) == TerminalStatus.WAITING_USER_ANSWER


def test_omp_long_retried_turn_is_not_cut_off(omp_retry):
    """The bound ends once the turn shows, however long it runs."""
    world, clock = omp_retry
    reports(world, "working")
    clock[0] += 3600.0
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


@pytest.mark.parametrize("drawn", ["╭── ⠹ 3s > model", "Working… ⟨esc⟩"])
def test_omp_drawn_activity_before_the_report_is_not_the_failed_turn(omp_retry, drawn):
    """The last report is still the failed turn's, so a spinner must not bring its ERROR back."""
    world, clock = omp_retry
    assert omp._TURN_ACTIVITY_PATTERN.search(drawn)
    assert world.provider._get_screen_status(drawn) == TerminalStatus.PROCESSING
    world.monitor._process_chunk(TID, drawn)
    assert world.provider.get_status(drawn) == TerminalStatus.PROCESSING
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    reports(world, "working")
    clock[0] += 3600.0
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


@pytest.mark.parametrize("end", ["working", "error", "blocked", "cleanup"])
def test_omp_wait_and_its_recheck_end_together(omp_retry, end):
    """A turn report and cleanup leave nothing of the wait behind."""
    world, _ = omp_retry
    assert world.provider._retry_since is not None
    assert world.provider.status_recheck_on_empty_buffer is True
    if end == "cleanup":
        world.provider.cleanup()
    else:
        reports(world, end)
    assert world.provider._retry_since is None
    assert world.provider.status_recheck_on_empty_buffer is False


def test_omp_wait_starts_only_for_an_allowed_send(make_world):
    """Another send while the signal is true gets main's rules, not the bounded wait."""
    world = make_world(OmpProvider, "omp")
    world.provider.mark_input_received()
    assert world.provider._retry_since is None
    assert world.provider.status_recheck_on_empty_buffer is False
    assert world.provider.error_is_failed_turn is False


@pytest.mark.parametrize("state", ["idle", "done"])
def test_omp_ready_report_after_the_timeout_lifts_error(make_world, omp_retry, state):
    """A slash command starts no turn; OMP's next ready report recovers it, as on main."""
    world, clock = omp_retry
    reports(world, "idle")
    clock[0] += 16.0
    assert world.monitor.get_status(TID) == ERROR
    reports(world, state)
    after_retry = world.monitor.get_status(TID)
    assert world.provider._retry_since is None

    plain = make_world(OmpProvider, "omp")
    reports(plain, state)
    assert after_retry == plain.monitor.get_status(TID) == TerminalStatus.COMPLETED


@pytest.mark.parametrize("read_error", [True, False])
def test_omp_late_accept_does_not_read_completed_while_the_turn_runs(omp_retry, read_error):
    """OMP reports ``idle`` as it accepts a message, also after the timeout, then ``working``."""
    world, clock = omp_retry
    clock[0] += 16.0
    if read_error:
        assert world.monitor.get_status(TID) == ERROR
    for state in ("idle", "working"):
        reports(world, state)
        # The inbox holds messages in ERROR, so it types nothing into the running turn.
        assert world.monitor.get_status(TID) == ERROR
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


def test_omp_late_idle_without_a_turn_is_still_bounded(omp_retry):
    """No status read came first: the ``idle`` must not bring back an endless PROCESSING."""
    world, clock = omp_retry
    clock[0] += 16.0
    reports(world, "idle")
    assert world.monitor.get_status(TID) == ERROR
    reports(world, "idle")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


def test_omp_second_send_waits_for_its_own_idle(omp_retry):
    """The first message's ``idle`` does not count as the second message's."""
    world, clock = omp_retry
    reports(world, "idle")
    terminal_service.dispatch_input(TID, "second")
    clock[0] += 16.0
    reports(world, "idle", "working")
    assert world.monitor.get_status(TID) == ERROR
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


def test_omp_two_messages_accepted_late_read_completed_while_the_turn_runs(omp_retry):
    """Pins a known limit, not a goal: only the first ``idle`` after the last message is ignored.

    OMP accepts both messages after the timeout. The second ``idle`` lifts ERROR although the
    turn is about to run, so a peer's message is typed into it. See docs/omp-cli.md.
    """
    world, clock = omp_retry
    clock[0] += 5.0
    terminal_service.dispatch_input(TID, "second")
    clock[0] += 16.0
    seen = []
    for state in ("idle", "idle", "working"):
        reports(world, state)
        seen.append(world.monitor.get_status(TID))
    assert seen == [ERROR, TerminalStatus.COMPLETED, TerminalStatus.COMPLETED]

    world.backend.send_keys.reset_mock()
    terminal_service.dispatch_input(
        TID, "from a peer", orchestration_type=OrchestrationType.SEND_MESSAGE, sender_id="peer"
    )
    world.backend.send_keys.assert_called_once()


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        pytest.param([("idle", "idle")], ERROR, id="one-chunk"),
        pytest.param([("idle",), ("idle",)], TerminalStatus.COMPLETED, id="two-chunks"),
    ],
)
def test_omp_two_late_idles_lift_error_only_in_separate_chunks(omp_retry, chunks, expected):
    """``idle`` reports that CAO reads together count as one."""
    world, clock = omp_retry
    clock[0] += 16.0
    for states in chunks:
        world.monitor._process_chunk(TID, "".join(report(state, "omp") for state in states))
    assert world.monitor.get_status(TID) == expected
    assert (world.provider._retry_since is not None) is (expected == ERROR)


def test_omp_late_first_idle_is_no_execution_evidence(omp_retry):
    """OMP accepted the message, but no turn was seen running yet."""
    world, clock = omp_retry
    clock[0] += 16.0
    reports(world, "idle")
    assert world.monitor.probe_execution_evidence(TID, world.provider) is False
    reports(world, "working")
    assert world.monitor.probe_execution_evidence(TID, world.provider) is True


@pytest.mark.parametrize("state", ["idle", "done"])
def test_omp_ready_report_inside_the_window_does_not_end_the_wait(omp_retry, state):
    """OMP reports ``idle`` as it accepts a paste, so early it says nothing of the new turn."""
    world, clock = omp_retry
    clock[0] += 14.9
    reports(world, state)
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    assert world.provider._retry_since is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"allow_failed_turn": True},
        {},
        {"orchestration_type": OrchestrationType.SEND_MESSAGE, "sender_id": "peer"},
    ],
)
def test_omp_second_send_inside_the_window_starts_the_wait_again(omp_retry, kwargs):
    """The last report is still the failed turn's, so the second message needs the wait too."""
    world, clock = omp_retry
    clock[0] += 10.0
    terminal_service.dispatch_input(TID, "second", **kwargs)
    world.backend.send_keys.assert_called_once()
    clock[0] += 14.9
    world.monitor._process_chunk(TID, "╭── ⠹ 3s > model")
    assert world.monitor.get_status(TID) == TerminalStatus.PROCESSING
    clock[0] += 0.1
    assert world.monitor.get_status(TID) == ERROR


def test_omp_second_send_is_bounded_on_a_silent_pane(omp_retry):
    """The re-check stays on, so the second wait also ends without output."""
    world, clock = omp_retry
    terminal_service.dispatch_input(TID, "second")
    clock[0] += 16.0
    assert world.monitor.get_status(TID) == ERROR


@pytest.mark.parametrize("read_error", [True, False])
def test_omp_late_working_after_the_timeout(omp_retry, read_error):
    """OMP runs again, but the monitor keeps an ERROR that was read until the turn ends."""
    world, clock = omp_retry
    clock[0] += 16.0
    if read_error:
        assert world.monitor.get_status(TID) == ERROR
    reports(world, "working")
    assert world.provider.get_status("") == TerminalStatus.PROCESSING
    expected = ERROR if read_error else TerminalStatus.PROCESSING
    assert world.monitor.get_status(TID) == expected
    reports(world, "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED


def test_omp_timeout_alone_does_not_end_the_recheck(omp_retry):
    """A caller can read the verdict and drop it; the monitor must still find it later."""
    world, clock = omp_retry
    clock[0] += 16.0
    assert [world.provider.get_status("") for _ in range(2)] == [ERROR, ERROR]
    assert world.provider.status_recheck_on_empty_buffer is True
    assert world.monitor.get_status(TID) == ERROR


def test_omp_swallowed_inbox_message_after_a_retried_turn_is_recovered(omp_retry):
    """The retry leaves no evidence behind, so #2127 still finds the draft and presses Enter."""
    world, _ = omp_retry
    reports(world, "working", "done")
    assert world.monitor.get_status(TID) == TerminalStatus.COMPLETED
    draft = (FIXTURES / "omp_composer_box_draft.txt").read_text(encoding="utf-8")
    message = world.provider.extract_current_composer(draft)
    kind = {"orchestration_type": OrchestrationType.SEND_MESSAGE, "sender_id": "peer"}
    terminal_service.dispatch_input(TID, message, **kind)
    assert world.monitor.probe_execution_evidence(TID, world.provider) is False
    world.backend.get_history.return_value = draft
    assert terminal_service.inbox_draft_pending(TID) is True

    started, boundary = terminal_service.redeliver_dropped_message_with_boundary(
        TID,
        message,
        1,
        full_resend_requires_probe=True,
        full_resend_requires_composer_evidence=True,
        screen_may_show_previous_turn=True,
        **kind,
    )

    assert started is False and boundary is not None
    world.backend.send_special_key.assert_called_once_with("cao-session", "window-0", "Enter")
    world.backend.send_keys.assert_called_once()
