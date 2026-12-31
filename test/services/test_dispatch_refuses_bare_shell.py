"""The delivery path must never type a task into a pane that is a bare shell (#1018).

``dispatch_input`` already refused when the cached status was ERROR. The
reporter's log showed why that is not enough: readiness was declared at
:57.655, the monitor flipped the terminal to ERROR at :57.831, and the task was
typed at :58.570 anyway -- the guard read a status that was one memory-service
call and one pane capture old, and it never looked at the pane itself. bash
then executed every line of the task text, including its backtick and ``$(...)``
substitutions.

The guard now re-reads the status immediately before the keystroke AND compares
the pane's foreground process with the shell captured before the CLI launched
(``shell_baseline``, persisted as the terminal's ``shell_command``). That second
check is the structural one: it holds for every provider that records a
baseline, whatever its own ``get_status`` says, and it does not depend on the
provider having finished initializing.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    ProviderExitedInputBlockedError,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.terminal_service import (
    dispatch_input,
    send_input,
    send_special_key,
)

METADATA = {
    "tmux_session": "cao-session",
    "tmux_window": "developer-abcd",
    "provider": "codex",
}

# The task text from the report: innocuous here, but bash ran it.
TASK = (
    "Code is in clone /home/u/markdown.dev/3, branch `fix-1244`. Review it and "
    "extract it e.g. `git -C <clone> archive fix-1244 | tar -x -C /tmp/out`"
)

PATCHES = (
    patch("cli_agent_orchestrator.services.terminal_service.MemoryService"),
    patch("cli_agent_orchestrator.services.terminal_service.status_monitor"),
    patch("cli_agent_orchestrator.services.terminal_service.update_last_active"),
    patch("cli_agent_orchestrator.services.terminal_service.provider_manager"),
    patch("cli_agent_orchestrator.backends.registry._backend"),
    patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata"),
)


@pytest.fixture
def harness():
    """Patch the collaborators ``dispatch_input`` touches and hand back the mocks."""
    started = [p.start() for p in PATCHES]
    memory_service, status_monitor, update_last_active, provider_manager, backend, metadata = (
        started
    )
    memory_service.return_value.get_curated_memory_context.return_value = ""
    metadata.return_value = dict(METADATA)
    # Real providers' dispatch bookkeeping reads the pane; give them text, not a mock.
    backend.get_history.return_value = ""
    status_monitor.get_status.return_value = TerminalStatus.IDLE
    provider = provider_manager.get_provider.return_value
    provider.paste_enter_count = 1
    provider.paste_submit_delay = 0.3
    provider.shell_baseline = "bash"
    provider.blocks_orchestrated_input_while_waiting_user_answer = False
    try:
        yield MagicMock(
            backend=backend,
            provider=provider,
            provider_manager=provider_manager,
            status_monitor=status_monitor,
            update_last_active=update_last_active,
            metadata=metadata,
        )
    finally:
        for p in reversed(PATCHES):
            p.stop()


class TestDispatchRefusesBareShell:
    def test_refuses_when_pane_is_back_at_the_shell(self, harness):
        """Cached status says IDLE; the pane's foreground process is the pre-launch shell."""
        harness.backend.get_pane_current_command.return_value = "bash"

        with pytest.raises(TerminalInputBlockedError, match="shell"):
            dispatch_input("1e293d67", TASK)

        harness.backend.send_keys.assert_not_called()
        harness.provider.mark_input_received.assert_not_called()
        harness.provider.record_dispatched_message.assert_not_called()
        harness.update_last_active.assert_not_called()

    def test_refusals_are_the_provider_exited_subclass(self, harness):
        """Both guards raise the subclass, so handlers that catch the base class are unchanged
        and the deferred-init path can tell a dead worker from a parked one."""
        harness.backend.get_pane_current_command.return_value = "bash"
        with pytest.raises(ProviderExitedInputBlockedError):
            dispatch_input("1e293d67", TASK)

        harness.backend.get_pane_current_command.return_value = "codex"
        harness.status_monitor.get_status.return_value = TerminalStatus.ERROR
        with pytest.raises(ProviderExitedInputBlockedError):
            dispatch_input("1e293d67", TASK)

        assert issubclass(ProviderExitedInputBlockedError, TerminalInputBlockedError)

    def test_refuses_when_status_flips_to_error_before_typing(self, harness):
        """The reporter's 150 ms: IDLE at the first read, ERROR by the time we would type."""
        harness.backend.get_pane_current_command.return_value = "codex"
        harness.status_monitor.get_status.side_effect = [
            TerminalStatus.IDLE,
            TerminalStatus.ERROR,
        ]

        with pytest.raises(TerminalInputBlockedError, match="ERROR state"):
            dispatch_input("1e293d67", TASK)

        harness.backend.send_keys.assert_not_called()

    def test_refusal_does_not_depend_on_initialized(self, harness):
        """A provider still mid-startup gets the same refusal as an initialized one."""
        harness.provider._initialized = False
        harness.backend.get_pane_current_command.return_value = "bash"

        with pytest.raises(TerminalInputBlockedError):
            send_input("1e293d67", TASK)

        harness.backend.send_keys.assert_not_called()

    def test_uses_persisted_shell_command_when_provider_lost_its_baseline(self, harness):
        """After a cao-server restart the baseline lives in the terminal's metadata."""
        harness.provider.shell_baseline = None
        harness.metadata.return_value = dict(METADATA, shell_command="zsh")
        harness.backend.get_pane_current_command.return_value = "zsh"

        with pytest.raises(TerminalInputBlockedError, match="zsh"):
            dispatch_input("1e293d67", TASK)

        harness.backend.send_keys.assert_not_called()

    def test_delivers_when_the_cli_is_in_the_foreground(self, harness):
        """The check is a veto, not a new requirement: a live codex is still delivered to."""
        harness.backend.get_pane_current_command.return_value = "codex"

        assert send_input("1e293d67", TASK) is True

        harness.backend.send_keys.assert_called_once()
        assert harness.backend.send_keys.call_args.args[2].endswith(TASK)

    def test_no_baseline_anywhere_falls_back_to_the_status_guard(self, harness):
        """A provider that never recorded a baseline keeps today's behaviour.

        Nothing to compare against means no pane check; the cached-status ERROR
        guard still applies. Documented as the remaining gap for providers that
        do not record ``shell_baseline``.
        """
        harness.provider.shell_baseline = None
        harness.backend.get_pane_current_command.return_value = "bash"

        assert send_input("1e293d67", TASK) is True

        harness.backend.send_keys.assert_called_once()

    def test_pane_lookup_failure_does_not_block_delivery(self, harness):
        """A failed foreground lookup is not evidence of an exit; the status guard remains."""
        harness.backend.get_pane_current_command.side_effect = RuntimeError("tmux gone")

        assert send_input("1e293d67", TASK) is True

        harness.backend.send_keys.assert_called_once()


class TestHerdrLooksOnceMoreBeforeThePaste:
    """The agent can exit after the check, while the send is being prepared."""

    @pytest.fixture
    def herdr(self, harness):
        """A real herdr backend; ``preparing`` runs when a send looks up its pane."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            herdr = HerdrBackend(send_delay_ms=0)
        herdr.preparing = MagicMock(return_value="w1:p2")
        with (
            patch("cli_agent_orchestrator.backends.registry._backend", herdr),
            patch("cli_agent_orchestrator.backends.herdr_backend.time.sleep"),
            patch.object(herdr, "_resolve_pane_id_from_window", herdr.preparing),
            patch.object(herdr, "get_history", return_value=""),
            patch.object(herdr, "get_pane_current_command", return_value="codex"),
            patch.object(herdr, "_run_herdr"),
        ):
            yield herdr

    @staticmethod
    def _typed(herdr):
        return [call.args[0][:2] for call in herdr._run_herdr.call_args_list]

    def test_refuses_an_agent_that_exits_while_the_send_is_prepared(self, herdr):
        def exits(*_args):
            herdr.get_pane_current_command.return_value = "bash"
            return "w1:p2"

        herdr.preparing.side_effect = exits

        with pytest.raises(ProviderExitedInputBlockedError, match="bash"):
            dispatch_input("1e293d67", TASK)

        assert self._typed(herdr) == []

    @pytest.mark.parametrize("front", ["codex", None], ids=["agent", "not-known"])
    def test_delivers_when_no_exit_is_sure(self, herdr, front):
        def changes(*_args):
            herdr.get_pane_current_command.return_value = front
            return "w1:p2"

        herdr.preparing.side_effect = changes

        dispatch_input("1e293d67", TASK)

        assert self._typed(herdr) == [["pane", "send-text"], ["pane", "send-keys"]]


class TestSpecialKeyRefusesBareShell:
    """A special key is typed input too, so a bare shell refuses it (#2166).

    Only the shell check applies. Status ERROR alone does not refuse a key: a
    live CLI can read ERROR after a swallowed Enter, and it still needs keys.
    """

    @pytest.mark.parametrize("status", [TerminalStatus.IDLE, TerminalStatus.ERROR])
    @pytest.mark.parametrize("key", ["Enter", "Space", "y", "C-d", "C-c"])
    def test_refuses_when_pane_is_back_at_the_shell(self, harness, key, status):
        """Whatever the cached status says, the foreground process is the pre-launch shell."""
        harness.status_monitor.get_status.return_value = status
        harness.backend.get_pane_current_command.return_value = "bash"

        with pytest.raises(ProviderExitedInputBlockedError, match="bare shell"):
            send_special_key("1e293d67", key)

        harness.backend.send_special_key.assert_not_called()
        harness.status_monitor.notify_input_sent.assert_not_called()
        harness.update_last_active.assert_not_called()

    @pytest.mark.parametrize(
        "lookup",
        [{"return_value": None}, {"side_effect": RuntimeError("cannot rebuild the provider")}],
        ids=["no-provider", "lookup-raises"],
    )
    def test_uses_persisted_shell_command_without_a_provider(self, harness, lookup):
        """After a restart the provider may not be rebuilt; the terminal's row still has the shell."""
        harness.provider_manager.get_provider.configure_mock(**lookup)
        harness.metadata.return_value = dict(METADATA, shell_command="zsh")
        harness.backend.get_pane_current_command.return_value = "zsh"

        with pytest.raises(ProviderExitedInputBlockedError, match="zsh"):
            send_special_key("1e293d67", "Enter")

        harness.backend.send_special_key.assert_not_called()

    def test_a_provider_that_cannot_be_rebuilt_still_gets_keys(self, harness):
        """Pins existing behavior: a failed provider lookup does not fail the key."""
        harness.provider_manager.get_provider.side_effect = RuntimeError("cannot rebuild")
        harness.metadata.return_value = dict(METADATA, shell_command="zsh")
        harness.backend.get_pane_current_command.return_value = "codex"

        assert send_special_key("1e293d67", "Enter") is True

        harness.backend.send_special_key.assert_called_once()

    @pytest.mark.parametrize("status", [TerminalStatus.IDLE, TerminalStatus.ERROR])
    def test_sends_when_the_cli_is_in_the_foreground(self, harness, status):
        """Pins existing behavior: a live CLI gets its key, on status ERROR too."""
        harness.status_monitor.get_status.return_value = status
        harness.backend.get_pane_current_command.return_value = "codex"

        assert send_special_key("1e293d67", "C-c") is True

        harness.backend.send_special_key.assert_called_once_with(
            "cao-session", "developer-abcd", "C-c"
        )

    def test_no_baseline_anywhere_still_sends(self, harness):
        """Pins existing behavior: a provider with no recorded shell has nothing to compare."""
        harness.provider.shell_baseline = None
        harness.backend.get_pane_current_command.return_value = "bash"

        assert send_special_key("1e293d67", "Enter") is True

        harness.backend.send_special_key.assert_called_once()

    def test_pane_lookup_failure_does_not_block_the_key(self, harness):
        """Pins existing behavior: a failed foreground lookup is not evidence of an exit."""
        harness.backend.get_pane_current_command.side_effect = RuntimeError("tmux gone")

        assert send_special_key("1e293d67", "Enter") is True

        harness.backend.send_special_key.assert_called_once()


def _every_provider_class():
    return [
        pytest.param(ProviderManager.provider_class(provider_type.value), id=provider_type.value)
        for provider_type in ProviderType
    ]


def _construct(provider_cls):
    """Build a real provider instance with the minimum each constructor accepts."""
    try:
        return provider_cls("1e293d67", "cao-session", "developer-abcd")
    except TypeError:
        return provider_cls("1e293d67", "cao-session", "developer-abcd", "developer")


class TestEveryProviderIsRefusedIntoABareShell:
    """Structural guard: the refusal does not depend on the provider class.

    Each real provider class, whatever its own ``get_status`` would say about the
    pane and whether or not it has finished initializing, is refused delivery
    when its pane's foreground process is the shell recorded as its
    ``shell_baseline``. The check lives in the shared delivery path and keys only
    on that attribute, so no provider type can be special-cased out of it.

    What this does NOT test (#1018 review, P3-1): that every provider records a
    baseline. Each case sets ``shell_baseline`` itself. In production only codex,
    kiro_cli and omp capture one in ``initialize()``; the other providers reach
    ``dispatch_input`` with ``shell_baseline`` None and get the status-only
    guard, as the CHANGELOG states. Capturing the baseline for every provider in
    ``terminal_service`` before ``provider.initialize()`` is the follow-up that
    would make this guard mean what its first wording claimed.
    """

    @pytest.mark.parametrize("provider_cls", _every_provider_class())
    def test_refused_before_initialization_completes(self, harness, provider_cls):
        provider = _construct(provider_cls)
        provider.shell_baseline = "zsh"
        if hasattr(provider, "_initialized"):
            provider._initialized = False
        harness.provider_manager.get_provider.return_value = provider
        harness.backend.get_pane_current_command.return_value = "zsh"

        with pytest.raises(TerminalInputBlockedError):
            dispatch_input("1e293d67", TASK)

        harness.backend.send_keys.assert_not_called()

    @pytest.mark.parametrize("provider_cls", _every_provider_class())
    def test_delivered_while_the_cli_runs(self, harness, provider_cls):
        provider = _construct(provider_cls)
        provider.shell_baseline = "zsh"
        harness.provider_manager.get_provider.return_value = provider
        harness.backend.get_pane_current_command.return_value = "some-cli"

        with patch.object(type(provider), "record_dispatched_message", lambda *a, **k: None):
            dispatch_input("1e293d67", TASK)

        harness.backend.send_keys.assert_called_once()


class TestDeferredInitTearsDownAnExitedProvider:
    """Review of #1018 (P2-2): assign must not report a bare shell as "waiting on a prompt".

    ``_schedule_deferred_init`` catches ``TerminalInputBlockedError`` to leave a
    worker that is parked on a real prompt alive for ``answer_user_prompt``. The
    delivery guards raise for a different reason -- the provider process is gone
    -- and on that path the same handling kept a dead worker registered, recorded
    the outcome as ``waiting_user_answer`` and told the supervisor to answer a
    prompt that does not exist. The guards now raise
    ``ProviderExitedInputBlockedError`` and the deferred path tears the worker
    down like any other startup failure.
    """

    METADATA = dict(METADATA, provider="kiro_cli", caller_id="supervisor1")

    @pytest.fixture
    def deferred(self):
        provider = MagicMock()
        provider.initialize = AsyncMock(return_value=True)
        provider.shell_baseline = "bash"
        provider.runtime_variant = None
        provider.paste_enter_count = 1
        provider.blocks_orchestrated_input_while_waiting_user_answer = False

        persist = MagicMock()
        notify = MagicMock()
        surface = AsyncMock()
        with (
            patch.object(terminal_service, "MemoryService") as memory_service,
            patch.object(terminal_service, "status_monitor") as status_monitor,
            patch.object(terminal_service, "provider_manager") as provider_manager,
            patch("cli_agent_orchestrator.backends.registry._backend") as backend,
            patch.object(
                terminal_service, "get_terminal_metadata", return_value=dict(self.METADATA)
            ),
            patch.object(terminal_service, "update_terminal_shell_command"),
            patch.object(terminal_service, "update_last_active"),
            patch.object(terminal_service, "_clear_deferred_init_external_owner", AsyncMock()),
            patch.object(terminal_service, "_persist_initial_delivery", persist),
            patch.object(terminal_service, "_notify_caller_of_deferred_failure", notify),
            patch.object(terminal_service, "_surface_deferred_init_failure", surface),
        ):
            memory_service.return_value.get_curated_memory_context.return_value = ""
            status_monitor.get_status.return_value = TerminalStatus.IDLE
            provider_manager.get_provider.return_value = provider
            backend.supports_event_inbox.return_value = False
            backend.get_history.return_value = ""
            yield MagicMock(
                provider=provider,
                backend=backend,
                status_monitor=status_monitor,
                persist=persist,
                notify=notify,
                surface=surface,
            )

    @pytest.mark.asyncio
    async def test_pane_back_at_shell_after_init_is_torn_down(self, deferred):
        """initialize() succeeded; by delivery time the pane's foreground process is bash again."""
        deferred.backend.get_pane_current_command.return_value = "bash"

        task = terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )
        await task

        deferred.backend.send_keys.assert_not_called()
        deferred.surface.assert_awaited_once()
        kwargs = deferred.surface.await_args.kwargs
        assert kwargs["kind"] == "provider_exited"
        assert kwargs["exception_type"] == "ProviderExitedInputBlockedError"
        assert "exited" in kwargs["message"]
        # The "parked on a prompt" branch did not run.
        assert not any(
            call.kwargs.get("kind") == "waiting_user_answer"
            for call in deferred.persist.call_args_list
        )
        assert not any(
            call.kwargs.get("delete_worker") is False for call in deferred.notify.call_args_list
        )

    @pytest.mark.asyncio
    async def test_error_status_at_delivery_is_torn_down(self, deferred):
        """The pre-existing ERROR guard takes the same path: the provider is gone, not asking."""
        deferred.backend.get_pane_current_command.return_value = "kiro-cli"
        deferred.status_monitor.get_status.return_value = TerminalStatus.ERROR

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        deferred.backend.send_keys.assert_not_called()
        deferred.surface.assert_awaited_once()
        assert deferred.surface.await_args.kwargs["kind"] == "provider_exited"

    @pytest.mark.asyncio
    async def test_a_real_prompt_is_still_left_alive(self, deferred):
        """The WAITING_USER_ANSWER branch is untouched: a parked worker is kept for the operator."""
        deferred.provider.blocks_orchestrated_input_while_waiting_user_answer = True
        deferred.backend.get_pane_current_command.return_value = "kiro-cli"
        deferred.status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        deferred.backend.send_keys.assert_not_called()
        deferred.surface.assert_not_awaited()
        assert any(
            call.kwargs.get("kind") == "waiting_user_answer"
            for call in deferred.persist.call_args_list
        )
        assert deferred.notify.call_args.kwargs.get("delete_worker") is False


class TestDeferredInitRefusedResubmitAfterATaskWasTyped:
    """Review round 2 of #1018 (P3): a refused RESUBMIT must not claim nothing was typed.

    The confirm loop re-sends when no PROCESSING follows the first paste. If the
    provider has stopped by then, the resubmit is refused by the same guards and
    lands in the same ``except`` as a refused first send -- but the task went into
    the pane at least once, into the provider or into the shell. Saying "nothing
    was typed" there invites the supervisor to assign it again as if it never ran.
    """

    METADATA = dict(METADATA, provider="kiro_cli", caller_id="supervisor1")

    @pytest.fixture
    def deferred(self):
        provider = MagicMock()
        provider.initialize = AsyncMock(return_value=True)
        provider.shell_baseline = "bash"
        provider.runtime_variant = None
        provider.paste_enter_count = 1
        provider.paste_submit_delay = 0.0
        provider.blocks_orchestrated_input_while_waiting_user_answer = False
        provider.requires_execution_evidence = False

        surface = AsyncMock()
        with (
            patch.object(terminal_service, "MemoryService") as memory_service,
            patch.object(terminal_service, "status_monitor") as status_monitor,
            patch.object(terminal_service, "provider_manager") as provider_manager,
            patch("cli_agent_orchestrator.backends.registry._backend") as backend,
            patch.object(
                terminal_service, "get_terminal_metadata", return_value=dict(self.METADATA)
            ),
            patch.object(terminal_service, "update_terminal_shell_command"),
            patch.object(terminal_service, "update_last_active"),
            patch.object(terminal_service, "_clear_deferred_init_external_owner", AsyncMock()),
            patch.object(terminal_service, "_persist_initial_delivery", MagicMock()),
            patch.object(terminal_service, "_notify_caller_of_deferred_failure", MagicMock()),
            patch.object(terminal_service, "_surface_deferred_init_failure", surface),
            # No PROCESSING ever follows the paste, so the confirm loop resubmits at once.
            patch.object(
                terminal_service, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)
            ),
        ):
            memory_service.return_value.get_curated_memory_context.return_value = ""
            status_monitor.get_status.return_value = TerminalStatus.IDLE
            provider_manager.get_provider.return_value = provider
            backend.supports_event_inbox.return_value = False
            backend.get_history.return_value = ""
            yield MagicMock(
                provider=provider, backend=backend, status_monitor=status_monitor, surface=surface
            )

    @pytest.mark.asyncio
    async def test_pane_back_at_shell_at_resubmit_reports_the_task_was_typed_at_least_once(
        self, deferred
    ):
        # kiro-cli in the foreground for the first paste; the shell by the time of the resubmit.
        pane = iter(["kiro-cli"])
        deferred.backend.get_pane_current_command.side_effect = lambda *_a, **_k: next(pane, "bash")

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        assert deferred.backend.send_keys.call_count == 1
        deferred.surface.assert_awaited_once()
        kwargs = deferred.surface.await_args.kwargs
        assert kwargs["kind"] == "provider_exited_after_dispatch"
        assert "typed into the worker's pane at least once" in kwargs["message"]
        assert "typed once" not in kwargs["message"]
        assert "nothing was typed" not in kwargs["message"]
        assert "delivery and effect are not confirmed" in kwargs["message"]

    @pytest.mark.asyncio
    async def test_error_status_at_resubmit_reports_the_task_was_typed_at_least_once(
        self, deferred
    ):
        deferred.backend.get_pane_current_command.return_value = "kiro-cli"
        statuses = iter([TerminalStatus.IDLE, TerminalStatus.IDLE])
        deferred.status_monitor.get_status.side_effect = lambda *_a, **_k: next(
            statuses, TerminalStatus.ERROR
        )

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        assert deferred.backend.send_keys.call_count == 1
        assert deferred.surface.await_args.kwargs["kind"] == "provider_exited_after_dispatch"

    @pytest.mark.asyncio
    async def test_a_successful_re_send_then_an_exit_does_not_say_once(self, deferred):
        """A re-send went through (a second pane write) before the provider was
        found gone at the next one: the detail must not say the task was typed once."""
        attempts = 0

        def redeliver(terminal_id, message, _attempt, _provider, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                boundary = terminal_service.dispatch_input(
                    terminal_id,
                    message,
                    registry=kwargs.get("registry"),
                    sender_id=kwargs.get("sender_id"),
                    orchestration_type=kwargs.get("orchestration_type"),
                    redelivery=True,
                    boundary_samples=kwargs.get("boundary_samples"),
                )
                return False, boundary
            raise ProviderExitedInputBlockedError(
                "provider exited after a successful re-send",
                reason=TerminalInputBlockedReason.PROVIDER_ERROR,
            )

        deferred.backend.get_pane_current_command.return_value = "kiro-cli"
        with patch.object(
            terminal_service, "redeliver_dropped_message_with_boundary", side_effect=redeliver
        ):
            await terminal_service._schedule_deferred_init(
                deferred.provider, "1e293d67", TASK, None, None
            )

        assert deferred.backend.send_keys.call_count == 2
        kwargs = deferred.surface.await_args.kwargs
        assert kwargs["kind"] == "provider_exited_after_dispatch"
        assert kwargs["typed"] is True
        assert "typed into the worker's pane at least once" in kwargs["message"]
        assert "delivery and effect are not confirmed" in kwargs["message"]
        assert "typed once" not in kwargs["message"]

    @pytest.mark.asyncio
    async def test_refused_first_send_still_says_nothing_was_typed(self, deferred):
        deferred.backend.get_pane_current_command.return_value = "bash"

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        deferred.backend.send_keys.assert_not_called()
        kwargs = deferred.surface.await_args.kwargs
        assert kwargs["kind"] == "provider_exited"
        assert "nothing was typed" in kwargs["message"]


class TestDeferredInitRefusedResubmitOnAPrompt:
    """A resubmit refused because the worker is waiting on a prompt must not say
    the task was not delivered.

    ``TerminalInputBlockedError`` is raised by the WAITING_USER_ANSWER guard both
    for a refused first send and for a refused RESUBMIT of the confirm loop. In
    the second case the task was typed at least once, so telling the supervisor
    it "has not been delivered" invites it to send the task again (#882), the
    same distinction ``provider_exited_after_dispatch`` draws (#1018).
    """

    METADATA = dict(METADATA, provider="kiro_cli", caller_id="supervisor1")

    @pytest.fixture
    def deferred(self):
        provider = MagicMock()
        provider.initialize = AsyncMock(return_value=True)
        provider.shell_baseline = "bash"
        provider.runtime_variant = None
        provider.paste_enter_count = 1
        provider.paste_submit_delay = 0.0
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.requires_execution_evidence = False

        persist = MagicMock()
        notify = MagicMock()
        surface = AsyncMock()
        with (
            patch.object(terminal_service, "MemoryService") as memory_service,
            patch.object(terminal_service, "status_monitor") as status_monitor,
            patch.object(terminal_service, "provider_manager") as provider_manager,
            patch("cli_agent_orchestrator.backends.registry._backend") as backend,
            patch.object(
                terminal_service, "get_terminal_metadata", return_value=dict(self.METADATA)
            ),
            patch.object(terminal_service, "update_terminal_shell_command"),
            patch.object(terminal_service, "update_last_active"),
            patch.object(terminal_service, "_clear_deferred_init_external_owner", AsyncMock()),
            patch.object(terminal_service, "_persist_initial_delivery", persist),
            patch.object(terminal_service, "_notify_caller_of_deferred_failure", notify),
            patch.object(terminal_service, "_surface_deferred_init_failure", surface),
            # No PROCESSING ever follows the paste, so the confirm loop resubmits at once.
            patch.object(
                terminal_service, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)
            ),
        ):
            memory_service.return_value.get_curated_memory_context.return_value = ""
            status_monitor.get_status.return_value = TerminalStatus.IDLE
            provider_manager.get_provider.return_value = provider
            backend.supports_event_inbox.return_value = False
            backend.get_history.return_value = ""
            backend.get_pane_current_command.return_value = "kiro-cli"
            yield MagicMock(
                provider=provider,
                backend=backend,
                status_monitor=status_monitor,
                persist=persist,
                notify=notify,
                surface=surface,
            )

    @staticmethod
    def _waiting_user_answer_persist(deferred):
        calls = [
            call
            for call in deferred.persist.call_args_list
            if call.kwargs.get("kind") == "waiting_user_answer"
        ]
        assert len(calls) == 1
        return calls[0]

    @pytest.mark.asyncio
    async def test_prompt_at_resubmit_reports_the_task_was_typed_at_least_once(self, deferred):
        # IDLE for the first paste; a prompt is open by the time of the resubmit.
        statuses = iter([TerminalStatus.IDLE, TerminalStatus.IDLE])
        deferred.status_monitor.get_status.side_effect = lambda *_a, **_k: next(
            statuses, TerminalStatus.WAITING_USER_ANSWER
        )

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        assert deferred.backend.send_keys.call_count == 1
        deferred.surface.assert_not_awaited()
        persisted = self._waiting_user_answer_persist(deferred)
        assert persisted.args[1] == "failed"
        detail = persisted.kwargs["message"]
        assert "not delivered" not in detail
        assert "typed into the worker's pane at least once" in detail
        assert "delivery and effect are not confirmed" in detail
        assert "typed once" not in detail
        assert "answer_user_prompt" in detail
        notice = deferred.notify.call_args.args[1]
        assert "not been delivered" not in notice
        assert "not delivered" not in notice
        assert "typed into the worker's pane at least once" in notice
        assert "delivery and effect are not confirmed" in notice
        assert "answer_user_prompt" in notice
        assert deferred.notify.call_args.kwargs.get("delete_worker") is False

    @pytest.mark.asyncio
    async def test_prompt_at_first_send_still_says_not_delivered(self, deferred):
        deferred.status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        deferred.backend.send_keys.assert_not_called()
        deferred.surface.assert_not_awaited()
        detail = self._waiting_user_answer_persist(deferred).kwargs["message"]
        assert "the initial message was not delivered" in detail
        assert "Answer the prompt (answer_user_prompt, or attach), then send" in detail
        notice = deferred.notify.call_args.args[1]
        assert "the assigned task has not been delivered" in notice
        assert "Use answer_user_prompt to clear the prompt" in notice
        assert "typed" not in detail + notice


class TestDeferredInitStoresWhetherTheTaskWasTyped:
    """What the prompt handler stores in ``initial_delivery``: the restart
    recovery reads ``typed`` to word its notice, so it must be in the row
    itself, not only in the detail text (#882).

    Only the database write is replaced; ``_persist_initial_delivery`` runs.
    """

    METADATA = dict(METADATA, provider="kiro_cli", caller_id="supervisor1")

    @pytest.fixture
    def deferred(self):
        provider = MagicMock()
        provider.initialize = AsyncMock(return_value=True)
        provider.shell_baseline = "bash"
        provider.runtime_variant = None
        provider.paste_enter_count = 1
        provider.paste_submit_delay = 0.0
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.requires_execution_evidence = False

        stored = MagicMock(return_value=True)
        notify = MagicMock()
        surface = AsyncMock()
        with (
            patch.object(terminal_service, "MemoryService") as memory_service,
            patch.object(terminal_service, "status_monitor") as status_monitor,
            patch.object(terminal_service, "provider_manager") as provider_manager,
            patch("cli_agent_orchestrator.backends.registry._backend") as backend,
            patch.object(
                terminal_service, "get_terminal_metadata", return_value=dict(self.METADATA)
            ),
            patch.object(terminal_service, "update_terminal_shell_command"),
            patch.object(terminal_service, "update_last_active"),
            patch.object(terminal_service, "_clear_deferred_init_external_owner", AsyncMock()),
            patch.object(terminal_service, "update_terminal_initial_delivery", stored),
            patch.object(terminal_service, "_notify_caller_of_deferred_failure", notify),
            patch.object(terminal_service, "_surface_deferred_init_failure", surface),
            patch.object(
                terminal_service, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)
            ),
        ):
            memory_service.return_value.get_curated_memory_context.return_value = ""
            status_monitor.get_status.return_value = TerminalStatus.IDLE
            provider_manager.get_provider.return_value = provider
            backend.supports_event_inbox.return_value = False
            backend.get_history.return_value = ""
            backend.get_pane_current_command.return_value = "kiro-cli"
            yield MagicMock(
                provider=provider,
                backend=backend,
                status_monitor=status_monitor,
                stored=stored,
                notify=notify,
                surface=surface,
            )

    @staticmethod
    def _failed_payload(deferred):
        payloads = [
            call.args[1]
            for call in deferred.stored.call_args_list
            if call.args[1].get("state") == "failed"
        ]
        assert len(payloads) == 1
        return payloads[0]

    @pytest.mark.asyncio
    async def test_a_refused_resubmit_stores_typed(self, deferred):
        statuses = iter([TerminalStatus.IDLE, TerminalStatus.IDLE])
        deferred.status_monitor.get_status.side_effect = lambda *_a, **_k: next(
            statuses, TerminalStatus.WAITING_USER_ANSWER
        )

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        assert deferred.backend.send_keys.call_count == 1
        payload = self._failed_payload(deferred)
        assert payload["kind"] == "waiting_user_answer"
        assert payload["typed"] is True
        assert "typed into the worker's pane at least once" in payload["message"]

    @pytest.mark.asyncio
    async def test_a_refused_first_send_stores_no_typed_marker(self, deferred):
        deferred.status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        deferred.backend.send_keys.assert_not_called()
        payload = self._failed_payload(deferred)
        assert payload["kind"] == "waiting_user_answer"
        assert "typed" not in payload
        assert "was not delivered" in payload["message"]

    @pytest.mark.asyncio
    async def test_a_failure_after_the_first_paste_is_surfaced_as_typed(self, deferred):
        """The other post-dispatch failures (here task_not_started) pass the marker on too."""
        deferred.provider.blocks_orchestrated_input_while_waiting_user_answer = False

        await terminal_service._schedule_deferred_init(
            deferred.provider, "1e293d67", TASK, None, None
        )

        assert deferred.backend.send_keys.call_count >= 1
        kwargs = deferred.surface.await_args.kwargs
        assert kwargs["kind"] == "task_not_started"
        assert kwargs["typed"] is True

    @pytest.mark.asyncio
    async def test_a_successful_re_send_then_a_refusal_does_not_say_once(self, deferred):
        """The confirm loop re-sent the task (a second pane write), saw no start
        and was refused on the next re-send: the task is in the pane twice, so
        no text may say it was typed once."""
        attempts = 0

        def redeliver(terminal_id, message, _attempt, _provider, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                boundary = terminal_service.dispatch_input(
                    terminal_id,
                    message,
                    registry=kwargs.get("registry"),
                    sender_id=kwargs.get("sender_id"),
                    orchestration_type=kwargs.get("orchestration_type"),
                    redelivery=True,
                    boundary_samples=kwargs.get("boundary_samples"),
                )
                return False, boundary
            raise TerminalInputBlockedError(
                "prompt opened after a successful re-send",
                reason=TerminalInputBlockedReason.WAITING_USER_ANSWER,
            )

        with patch.object(
            terminal_service, "redeliver_dropped_message_with_boundary", side_effect=redeliver
        ):
            await terminal_service._schedule_deferred_init(
                deferred.provider, "1e293d67", TASK, None, None
            )

        assert deferred.backend.send_keys.call_count == 2
        payload = self._failed_payload(deferred)
        assert payload["kind"] == "waiting_user_answer"
        assert payload["typed"] is True
        notice = deferred.notify.call_args.args[1]
        for text in (payload["message"], notice):
            assert "typed into the worker's pane at least once" in text
            assert "delivery and effect are not confirmed" in text
            assert "once already" not in text
            assert "not delivered" not in text
