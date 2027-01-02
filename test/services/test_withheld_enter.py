"""A message whose Enter was kept back is listed, and the next one waits for it (issue #1523).

The real ``deliver_pending``, ``dispatch_input``, database and ``GET /needs-you``
list run on the pane, clock and status monitor of ``test_late_message_time``.
The Claude Code provider reads the input box.
"""

import threading
from datetime import timedelta
from test.services.test_late_message_time import FIXTURES, _make_provider, rig  # noqa: F401
from test.services.test_native_status_dialog_backstop import ASK_USER_QUESTION, DIALOG_PANES
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers.base import BaseProvider, ComposerPasteToken
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.services import delegation_callback_service as callbacks
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import needs_you
from cli_agent_orchestrator.services import status_monitor as monitor_module
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.inbox_service import DELIVERY_DEFERRED, InboxService
from cli_agent_orchestrator.services.status_monitor import StatusMonitor, StatusObservation
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

T = "term-1"
RAIL = "─" * 40


class _ProviderThatCannotReadItsBox(MagicMock):
    extract_current_composer = BaseProvider.extract_current_composer


@pytest.fixture
def desk(rig, monkeypatch):  # noqa: F811
    """``rig`` with a dialog that opens after each paste while ``rig.opens`` is True."""
    service = InboxService()
    monkeypatch.setattr(inbox_module, "inbox_service", service)
    monkeypatch.setattr(needs_you, "inbox_service", service)
    monkeypatch.setattr(needs_you, "_terminal_items", lambda: [])
    monkeypatch.setattr(needs_you, "_plan_items", lambda: [])
    monitor, pane = ts.status_monitor, rig.pane

    def status(value):
        rig.screen = monitor.get_status.return_value = value
        monitor.status_observation.side_effect = lambda _tid: StatusObservation(value, 100)

    def draw(composer):
        if rig.screen == TerminalStatus.WAITING_USER_ANSWER:
            return DIALOG_PANES[ASK_USER_QUESTION]
        return f"● Done.\n\n{RAIL}\n❯\xa0{composer}\n{RAIL}\n"

    def send_keys(_session, _window, text, *, pre_submit_hook=None, **_kwargs):
        pane.pastes.append(text)
        pane.composer += text
        if rig.opens:
            status(TerminalStatus.WAITING_USER_ANSWER)
        if pre_submit_hook is not None and pre_submit_hook() is True:
            return
        pane.press_enter()

    # On tmux the dialog itself counts as work on the last input.
    monitor.started_on_last_input.return_value = True
    rig.provider.blocks_orchestrated_input_while_waiting_user_answer = True
    rig.provider.extract_current_composer = _make_provider("claude_code").extract_current_composer
    pane.batches_inbox_messages = lambda: True
    pane.draw, pane.send_keys = draw, send_keys
    rig.opens, rig.status, rig.screen = True, status, None
    rig.send = lambda: service.deliver_pending(T, registry=None)
    rig.sweep = service.reconcile_orphaned_messages
    return rig


def _statuses():
    return [m.status for m in database.get_inbox_messages(T, limit=10, after_id=0)]


def _leave_first_message_unsubmitted(desk):
    """Type "one" under a dialog, then answer the dialog: the agent is idle again."""
    desk.queue("one")
    assert desk.send() == 1
    assert (desk.pane.pastes, desk.pane.submitted) == (["one"], [])
    desk.opens = False
    desk.status(TerminalStatus.COMPLETED)


def test_the_terminal_is_listed_without_the_text(desk):
    desk.queue("one")
    assert desk.send() == 1
    assert desk.pane.submitted == []
    assert _statuses() == [MessageStatus.DELIVERED]
    assert needs_you.collect() == [
        {"kind": "unconfirmed_messages", "id": T, "waiting_since": desk.now.isoformat()}
    ]


def test_the_next_message_is_not_typed_onto_the_first(desk, caplog):
    _leave_first_message_unsubmitted(desk)
    desk.queue("two")
    with caplog.at_level("INFO"):
        assert [desk.send(), desk.send()] == [DELIVERY_DEFERRED] * 2
    assert desk.pane.pastes == ["one"]
    assert _statuses() == [MessageStatus.DELIVERED, MessageStatus.PENDING]
    assert caplog.text.count("may still hold a message that was typed and not submitted") == 1
    assert [item["id"] for item in needs_you.collect()] == [T]

    desk.pane.press_enter()  # the person
    assert desk.send() == 1
    assert desk.pane.submitted == ["one", "two"]
    assert needs_you.collect() == []


def test_the_sweep_ends_the_item_without_a_next_message(desk):
    """Enter in the window of an idle terminal causes no status event: only the sweep looks."""
    _leave_first_message_unsubmitted(desk)
    desk.sweep()
    assert len(needs_you.collect()) == 1
    desk.pane.press_enter()
    desk.sweep()
    assert needs_you.collect() == []


@pytest.mark.parametrize("queued", [False, True], ids=["empty-queue", "queued-message"])
def test_a_ready_event_does_not_read_the_box_on_the_event_loop(desk, queued):
    """The herdr reader serves every terminal, and a hung pane read lasts until its timeout."""
    _leave_first_message_unsubmitted(desk)
    if queued:
        desk.queue("two")
    else:
        desk.pane.press_enter()
    service, readers, looks = inbox_module.inbox_service, [], []
    look, background = ts.input_box_may_hold, service.deliver_pending_in_background

    def may_hold(*args):
        readers.append(threading.current_thread())
        return look(*args)

    with (
        patch.object(ts, "input_box_may_hold", may_hold),
        patch.object(
            service, "deliver_pending_in_background", lambda *args: looks.append(background(*args))
        ),
    ):
        result = service.deliver_pending(T, wait_for_lock=False)
        assert threading.current_thread() not in readers
        assert result == (DELIVERY_DEFERRED if queued else 0)
        (done,) = looks
        done.result(timeout=20)
    assert readers
    assert desk.pane.pastes == ["one"]  # "two" still waits
    assert [item["id"] for item in needs_you.collect()] == ([T] if queued else [])


def _to_the_shell(desk):
    """The agent exits, or on tmux is only suspended (Ctrl+Z). Returns what ``fg`` does."""
    draw = desk.pane.draw
    desk.pane.draw = lambda _composer: "user@host:~/repo$ "
    desk.provider.shell_baseline = "bash"
    desk.pane.get_pane_current_command = lambda *_args: "bash"

    def back():
        desk.pane.draw = draw
        desk.pane.get_pane_current_command = lambda *_args: "claude"

    return back


def test_the_next_message_fails_once_the_agent_has_exited_to_its_shell(desk):
    """No input box comes back there, so a message that waits for it would wait for good."""
    _leave_first_message_unsubmitted(desk)
    start_again = _to_the_shell(desk)
    desk.queue("two")
    desk.send()
    assert desk.pane.pastes == ["one"]
    assert _statuses() == [MessageStatus.DELIVERED, MessageStatus.FAILED]
    assert [item["id"] for item in needs_you.collect()] == [T]

    start_again()
    desk.pane.composer = ""
    desk.queue("three")
    assert desk.send() == 1
    assert desk.pane.submitted == ["three"]
    assert needs_you.collect() == []


@pytest.mark.parametrize("meanwhile", ["sweep", "message"])
def test_a_suspended_agent_still_holds_the_text(desk, meanwhile):
    _leave_first_message_unsubmitted(desk)
    fg = _to_the_shell(desk)
    if meanwhile == "message":
        desk.queue("two")
        desk.send()
        assert _statuses() == [MessageStatus.DELIVERED, MessageStatus.FAILED]
    desk.sweep()
    fg()
    desk.queue("three")
    assert desk.send() == DELIVERY_DEFERRED
    assert desk.pane.pastes == ["one"]


def test_a_prompt_that_the_cli_suggests_does_not_hold_the_inbox(desk):
    _leave_first_message_unsubmitted(desk)
    desk.pane.press_enter()
    draw = desk.pane.draw
    desk.pane.draw = lambda composer: draw(composer or "now write the tests")
    desk.queue("two")
    assert desk.send() == 1
    assert desk.pane.submitted == ["one", "two"]
    assert needs_you.collect() == []


def test_another_active_pane_does_not_make_the_text_look_gone(desk):
    """In a window that a person split, the agent's own box still tells what became of the text."""
    _leave_first_message_unsubmitted(desk)
    own_screen = desk.pane.get_history
    desk.pane.get_history = lambda *args, input_pane=False, **kwargs: (
        "" if input_pane else own_screen(*args, **kwargs)
    )
    desk.sweep()
    assert [item["id"] for item in needs_you.collect()] == [T]
    draw, desk.pane.draw = desk.pane.draw, lambda _composer: "● Done."  # no box on screen
    ts.status_monitor.note_input_not_submitted.reset_mock()
    desk.sweep()
    ts.status_monitor.note_input_not_submitted.assert_not_called()
    assert [item["id"] for item in needs_you.collect()] == [T]
    desk.pane.draw = draw
    desk.pane.press_enter()
    desk.sweep()
    assert needs_you.collect() == []


LONG = "Please rename the module and " + "keep every import working, " * 12 + "then commit this"


@pytest.mark.parametrize(
    "text, box, held",
    [
        ("ok", "ok", True),
        ("ok", "ok please", True),
        ("ok", "› ok\n  gpt-5 · ~/repo", True),
        ("ok", "look at the logs", True),  # in doubt it waits
        ("ok", "now write the tests", False),
        ("???", "???", True),
        ("???", "now write the tests", True),
        (LONG, "???", True),
        (LONG, "", False),
        (LONG, None, True),
        (LONG, LONG.replace(" ", "\n  "), True),
        (LONG, LONG + " and tell me", True),
        (LONG, LONG[60:220], True),
        (LONG, "working, then commit this\nand tell me", True),
        (LONG, "Please rename the module and stop", True),
        (LONG, "now write the tests", False),
        (LONG, "[Pasted text #1 +299 lines] and tell me", True),
        (LONG, "see [Pasted\n  Content 30000 chars]", True),
        ("a\nb\nc", ComposerPasteToken("[Pasted text #1 +2 lines]", 2, "newlines"), True),
    ],
)
def test_what_counts_as_the_text(desk, text, box, held):
    desk.provider.extract_current_composer = lambda _view: box
    assert ts.input_box_may_hold(T, text) is held


MSG1 = "MSG1: refactor module A so the retry policy lives in one place"
MSG2 = (
    "MSG2: write tests for module B covering the retry policy, the backoff schedule, the "
    "jitter bounds, the max-attempts ceiling, the circuit breaker reset, and the metrics "
    "emitted on every attempt so the dashboard can show failures per minute"
)
MIGRATION = "Run the migration once.\n  Then report the row counts.\n\nDo not retry on failure."
PONG = "Reply with exactly one word: PONG"
CODEX_DRAFT = """\
L01 quiet river carried small paper boats past the old mill
L02 river carried small paper boats past the old mill while
L03 carried small paper boats past the old mill while a hero
L04 small paper boats past the old mill while a heron watche
L05 paper boats past the old mill while a heron watched from
L06 boats past the old mill while a heron watched from the r
L07 past the old mill while a heron watched from the reeds t
L08 the old mill while a heron watched from the reeds the qu
L09 old mill while a heron watched from the reeds the quiet
L10 mill while a heron watched from the  last word: marblefinch"""
QWEN = "CAO record this retained draft only once"
PASTE = "\n".join(f"a line {n} that no screen shows" for n in range(300))
SCREENS = {
    "claude_code": {
        "claude_code_composer_single_line": MSG1,
        "claude_code_composer_wrapped": MSG2,
        "claude_code_composer_multi_line": MIGRATION,
        "claude_code_composer_paste_token": PASTE,
        "claude_code_974_turn_ended_queued_in_transcript": None,
    },
    "kiro_cli": {
        "kiro_cli_tui_composer_single_line": MSG1,
        "kiro_cli_tui_composer_wrapped": MSG2,
        "kiro_cli_tui_composer_multi_line": MIGRATION,
        "kiro_cli_tui_composer_paste_token": PASTE,
        "kiro_cli_tui_composer_two_paste_tokens": PASTE,
    },
    "codex": {
        "codex_composer_draft": CODEX_DRAFT,
        "codex_composer_paste_token": PASTE,
        "codex_composer_empty": None,
    },
    "kimi_cli": {
        "kimi_code_composer_transcript_and_draft": MSG1,
        "kimi_code_composer_wrapped": MSG2,
        "kimi_code_composer_multiline": MIGRATION,
        "kimi_code_composer_collapsed": PASTE,
        "kimi_code_composer_transcript_only": None,
    },
    "cursor_cli": {
        "cursor_cli_composer_collapsed": PASTE,
        "cursor_cli_composer_collapsed_with_text": PASTE,
    },
    "omp": {
        "omp_composer_band_draft": MSG1,
        "omp_composer_box_draft": MSG1,
        "omp_composer_band_wrapped": MSG2,
        "omp_composer_box_multiline": MIGRATION,
        "omp_composer_collapsed": PASTE,
        "omp_composer_band_empty": None,
        "omp_composer_box_hint": None,
    },
    "antigravity_cli": {
        "agy_composer_transcript_and_draft": PONG,
        "agy_composer_multiline": "Line one of a test message.\nLine two of a test message.",
        "agy_composer_transcript_only": None,
    },
    "qwen_cli": {
        "qwen_cli_composer_transcript_and_draft": QWEN,
        "qwen_cli_composer_multiline": (
            "第一行 retained draft\n\nsecond line with literal spacing"
        ),
        "qwen_cli_composer_transcript_only": None,
    },
}


@pytest.mark.parametrize(
    "provider, screen, text",
    [(cli, name, text) for cli, screens in SCREENS.items() for name, text in screens.items()],
)
def test_saved_screens_of_every_cli_whose_box_can_be_read(desk, provider, screen, text):
    """``text`` is what the box on the screen holds, ``None`` if it is empty."""
    desk.provider = _make_provider(provider)
    view = strip_terminal_escapes((FIXTURES / f"{screen}.txt").read_text())
    desk.pane.draw = lambda _composer: view
    if text is None:
        assert ts.input_box_may_hold(T, MSG1) is False
        return
    assert ts.input_box_may_hold(T, text) is True
    # Another text is in the box. A collapsed paste hides whose it is.
    assert ts.input_box_may_hold(T, "zebra quilts, please") is (text == PASTE)


# Qwen Code's large-paste placeholder, from its source: no saved screen shows one.
QWEN_PASTE = "[Pasted Content 1500 chars]"
# How Antigravity shows a large paste is not known.
NO_PASTE_SAMPLE = {"antigravity_cli"}


def test_every_cli_whose_box_can_be_read_has_a_collapsed_paste_above(desk):
    """A new one needs a screen with ``PASTE``, and with it a marker in ``_PASTE_MARKERS``."""
    classes = {cli.value: ProviderManager.provider_class(cli.value) for cli in ProviderType}
    readable = {
        cli
        for cli, cls in classes.items()
        if cls.extract_current_composer is not BaseProvider.extract_current_composer
    }
    shown = {cli for cli, screens in SCREENS.items() if PASTE in screens.values()}
    assert readable == shown | {"qwen_cli"} | NO_PASTE_SAMPLE
    desk.provider.extract_current_composer = lambda _view: QWEN_PASTE
    assert ts.input_box_may_hold(T, PASTE) is True


def test_a_deleted_terminal_is_forgotten(desk, monkeypatch):
    _leave_first_message_unsubmitted(desk)
    monkeypatch.setattr(ts, "get_terminal_metadata", lambda _id: None)
    monkeypatch.setattr(inbox_module, "get_terminal_metadata", lambda _id: None)
    desk.status(TerminalStatus.UNKNOWN)
    desk.sweep()
    assert inbox_module.inbox_service.unconfirmed_since() == {}


def test_a_box_that_is_not_on_screen_may_hold_the_text(desk):
    _leave_first_message_unsubmitted(desk)
    desk.queue("two")
    desk.pane.draw = lambda _composer: "● Working"
    assert desk.send() == DELIVERY_DEFERRED
    assert len(needs_you.collect()) == 1


def test_a_message_sent_in_the_middle_of_a_turn_waits_too(desk, monkeypatch):
    _leave_first_message_unsubmitted(desk)
    monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", True)
    desk.provider.accepts_input_while_processing = True
    desk.status(TerminalStatus.PROCESSING)
    desk.queue("two")
    assert desk.send() == DELIVERY_DEFERRED
    assert desk.pane.pastes == ["one"]


def test_a_cli_whose_box_is_never_readable_does_not_block_its_inbox(desk):
    """KNOWN LIMIT, pinned: nothing can tell when the text is gone, so the two texts join."""
    desk.provider = _ProviderThatCannotReadItsBox(
        blocks_orchestrated_input_while_waiting_user_answer=True,
        batches_inbox_messages=False,
        supports_direct_status_probe=False,
        assume_processing_on_dispatch=False,
        paste_enter_count=1,
        shell_baseline=None,
    )
    _leave_first_message_unsubmitted(desk)
    desk.sweep()
    desk.queue("two")
    refusal = TerminalInputBlockedError(
        "dialog", reason=TerminalInputBlockedReason.WAITING_USER_ANSWER
    )
    with patch.object(ts, "dispatch_input", side_effect=refusal):
        assert desk.send() == DELIVERY_DEFERRED
    assert len(needs_you.collect()) == 1, "nothing was typed, so the item stays"
    assert desk.send() == 1
    assert desk.pane.submitted == ["onetwo"]
    assert needs_you.collect() == []


def test_a_terminal_with_nothing_left_unsubmitted_is_not_read(desk):
    desk.opens = False
    desk.queue("one")
    with patch.object(ts, "input_box_may_hold") as read:
        assert desk.send() == 1
        desk.sweep()
    read.assert_not_called()
    assert desk.pane.submitted == ["one"]


@pytest.fixture(params=["tmux", "herdr"])
def watched(request, desk, monkeypatch):
    """``desk`` on a real ``StatusMonitor``, with the callbacks that end a wait."""
    native = request.param == "herdr"
    backend = MagicMock()
    backend.supports_event_inbox.return_value = native
    monkeypatch.setattr(registry, "get_backend", lambda: backend)
    monkeypatch.setattr(monitor_module, "provider_manager", MagicMock())
    monkeypatch.setattr(monitor_module, "_queue_status_transition", MagicMock())
    monkeypatch.setattr(monitor_module, "bus", MagicMock())
    monkeypatch.setattr(callbacks, "inbox_service", inbox_module.inbox_service)
    monkeypatch.setattr(callbacks, "status_monitor", ts.status_monitor)
    monkeypatch.setattr(callbacks, "_last_response", lambda _id: "the last answer")
    monkeypatch.setattr(callbacks, "_deliver", lambda *_args: None)
    clock = [1000.0]
    monkeypatch.setattr(monitor_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(callbacks, "_monotonic", lambda: clock[0])
    real = StatusMonitor()
    for name in (
        "notify_input_sent",
        "started_on_last_input",
        "last_input_at",
        "note_input_not_submitted",
    ):
        getattr(ts.status_monitor, name).side_effect = getattr(real, name)
    set_status = desk.status

    def status(value):
        clock[0] += 1
        set_status(value)
        if not native:
            with real._lock:
                real._capture_generation[T] = real._capture_generation.get(T, 0) + 1
                real._output_generation[T] = real._output_generation.get(T, 0) + 1
            real._apply_detection(T, value)
            set_status(real._last_status[T])  # can lag behind the screen
            desk.screen = value
        elif value in (TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER):
            real.note_native_activity(T)
        clock[0] += 1

    def turn(*, sweep=False):
        status(TerminalStatus.PROCESSING)
        if sweep:
            desk.sweep()
            assert desk.check() == 0, "the turn is not over"
        status(TerminalStatus.COMPLETED)

    def wait(seconds):
        clock[0] += seconds

    desk.status, desk.turn, desk.wait = status, turn, wait
    desk.check = lambda: callbacks.evaluate_completion(T)
    monkeypatch.setattr(database, "_utcnow", lambda: desk.now)
    return desk


def _ask(desk, text, sender):
    database.create_terminal(sender, "cao-s", "asker", "claude_code")
    message_id = desk.queue(text, sender=sender)
    database.create_delegation_edge(sender, T, EdgeSource.SEND_MESSAGE, message_id=message_id)
    assert desk.send() == 1


@pytest.fixture
def asked(watched):
    """A question typed under a dialog, which is still open."""
    _ask(watched, "one", "sender-1")
    watched.status(TerminalStatus.WAITING_USER_ANSWER)
    watched.opens = False
    return watched


@pytest.fixture
def asked_mid_turn(watched, monkeypatch):
    """``asked``, but typed by eager delivery while the agent works on a task of ``sender-0``."""
    monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", True)
    watched.opens = False
    _ask(watched, "task", "sender-0")
    watched.status(TerminalStatus.PROCESSING)
    watched.now += timedelta(minutes=1)
    watched.opens = True
    _ask(watched, "one", "sender-1")
    assert (watched.pane.submitted, watched.pane.composer) == (["task"], "one")
    watched.status(TerminalStatus.WAITING_USER_ANSWER)
    watched.opens = False
    return watched


def _notices(caller="sender-1"):
    return [m.message for m in database.get_inbox_messages(caller, limit=10)]


def _only_the_pickup_notice_comes(desk):
    assert desk.check() == 0
    assert _notices() == []
    desk.wait(callbacks.DELEGATION_PICKUP_TIMEOUT_SECONDS)
    assert desk.check() == 1
    assert "showed no sign of work" in _notices()[0]


def test_only_the_answer_to_the_question_is_forwarded(asked):
    asked.turn(sweep=True)
    assert asked.check() == 0
    asked.wait(3600)
    assert asked.check() == 0
    assert _notices() == []

    asked.pane.press_enter()  # the person
    asked.turn(sweep=True)
    assert asked.check() == 1
    assert "went idle without calling send_message" in _notices()[0]


def test_the_answer_is_forwarded_if_the_box_is_not_on_screen_during_the_turn(asked):
    asked.turn()
    assert asked.check() == 0
    asked.pane.press_enter()
    draw = asked.pane.draw
    asked.pane.draw = lambda _composer: "● Working"
    asked.status(TerminalStatus.PROCESSING)
    asked.sweep()
    asked.status(TerminalStatus.COMPLETED)
    assert asked.check() == 0, "the box can come back late"
    asked.pane.draw = draw
    assert asked.check() == 1
    assert "went idle without calling send_message" in _notices()[0]


@pytest.mark.parametrize("typed", ["", "go on"])
def test_the_answer_is_forwarded_if_the_text_is_submitted_through_cao(asked, typed):
    """An Enter from the key route, or direct input that is typed onto the text."""
    asked.turn()
    assert asked.check() == 0
    ts.status_monitor.notify_input_sent(T)
    asked.pane.composer += typed
    asked.pane.press_enter()
    asked.turn(sweep=True)
    assert asked.check() == 1
    assert "went idle without calling send_message" in _notices()[0]


@pytest.mark.parametrize("seen", [False, True])
def test_nothing_is_forwarded_if_the_agent_starts_while_the_box_is_read(asked, seen):
    asked.turn()
    if seen:
        assert asked.check() == 0
    asked.pane.press_enter()
    draw = asked.pane.draw

    def draw_and_start(composer):
        asked.pane.draw = draw
        asked.status(TerminalStatus.PROCESSING)
        return draw(composer)

    asked.pane.draw = draw_and_start
    assert asked.check() == 0
    assert _notices() == []


def test_a_question_removed_after_the_turn_ends_with_the_pickup_notice(asked):
    asked.turn()
    assert asked.check() == 0
    asked.pane.composer = ""
    _only_the_pickup_notice_comes(asked)


@pytest.mark.parametrize("sweep", [False, True])
def test_a_question_gone_before_the_turn_ends_is_not_answered_by_that_turn(asked, sweep):
    """The dialog took it, or a person deleted or submitted it: nothing tells which."""
    asked.pane.composer = ""
    asked.turn(sweep=sweep)
    _only_the_pickup_notice_comes(asked)


def test_a_question_submitted_during_the_turn_gets_the_answer_of_the_next_one(asked):
    asked.pane.press_enter()
    asked.turn(sweep=True)
    assert asked.check() == 0
    asked.turn(sweep=True)
    assert asked.check() == 1
    assert "went idle without calling send_message" in _notices()[0]


def test_a_question_in_a_box_that_is_never_readable_ends_with_the_pickup_notice(asked):
    with patch.object(ts, "input_box_may_hold", return_value=None):
        asked.turn()
        _only_the_pickup_notice_comes(asked)


def test_a_question_left_behind_at_the_shell_ends_with_the_pickup_notice(asked):
    asked.turn(sweep=True)
    _to_the_shell(asked)
    _only_the_pickup_notice_comes(asked)


def _the_turn_answers_only_the_task(desk):
    assert desk.check() == 1
    assert "went idle without calling send_message" in _notices("sender-0")[0]
    assert _notices() == []


@pytest.mark.parametrize("sweep", [False, True])
def test_a_wait_from_before_the_text_gets_the_answer_of_its_turn(asked_mid_turn, sweep):
    asked_mid_turn.turn()
    if sweep:
        asked_mid_turn.sweep()
    _the_turn_answers_only_the_task(asked_mid_turn)
    assert asked_mid_turn.check() == 0

    asked_mid_turn.pane.press_enter()  # the person
    asked_mid_turn.turn(sweep=True)
    assert asked_mid_turn.check() == 1
    assert "went idle without calling send_message" in _notices()[0]
    assert len(_notices("sender-0")) == 1


@pytest.mark.parametrize("sweep", [False, True])
def test_a_wait_from_before_the_text_is_not_held_if_the_text_is_gone(asked_mid_turn, sweep):
    asked_mid_turn.pane.composer = ""
    asked_mid_turn.turn()
    if sweep:
        asked_mid_turn.sweep()
    _the_turn_answers_only_the_task(asked_mid_turn)
    _only_the_pickup_notice_comes(asked_mid_turn)


def test_a_wait_from_before_the_text_is_not_held_by_a_box_that_is_never_readable(asked_mid_turn):
    with patch.object(ts, "input_box_may_hold", return_value=None):
        asked_mid_turn.turn()
        _the_turn_answers_only_the_task(asked_mid_turn)
        _only_the_pickup_notice_comes(asked_mid_turn)


@pytest.mark.parametrize("box", ["holds the text", "is empty", "is never readable"])
def test_a_wait_is_held_if_the_text_is_a_reply_that_its_task_needs(watched, box):
    """The agent asked another worker. The turn before the reply ended without the result."""
    watched.opens = False
    _ask(watched, "task", "sender-0")
    database.create_terminal("worker-2", "cao-s", "helper", "claude_code")
    edge = database.create_delegation_edge(T, "worker-2", EdgeSource.ASSIGN)
    database.mark_assign_edges_delivered("worker-2")
    watched.turn()
    assert watched.check() == 0

    watched.now += timedelta(minutes=1)
    reply = watched.queue("the result", sender="worker-2")
    assert database.mark_reply_in_flight(edge.id, reply)
    watched.opens = True
    assert watched.send() == 1
    assert database.list_open_edges_out_of(T) == []
    watched.status(TerminalStatus.WAITING_USER_ANSWER)
    watched.opens = False
    if box == "is empty":
        watched.pane.composer = ""
    unreadable = {"return_value": None} if box == "is never readable" else {}
    with patch.object(ts, "input_box_may_hold", **(unreadable or {"wraps": ts.input_box_may_hold})):
        watched.turn()
        assert watched.check() == 0
    assert _notices("sender-0") == []

    if box == "holds the text":
        watched.pane.press_enter()  # the person
        watched.turn(sweep=True)
        assert watched.check() == 1
        assert "went idle without calling send_message" in _notices("sender-0")[0]


def test_an_agent_that_sent_both_messages_waits_for_the_second_answer(watched, monkeypatch):
    monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", True)
    watched.opens = False
    _ask(watched, "task", "sender-0")
    watched.status(TerminalStatus.PROCESSING)
    watched.now += timedelta(minutes=1)
    watched.opens = True
    watched.queue("one", sender="sender-0")
    assert watched.send() == 1
    watched.status(TerminalStatus.WAITING_USER_ANSWER)
    watched.opens = False
    watched.turn()
    assert watched.check() == 0
    watched.pane.press_enter()  # the person
    watched.turn(sweep=True)
    assert watched.check() == 1
    assert len(_notices("sender-0")) == 1


def test_no_wait_ends_while_the_box_is_not_on_screen(asked_mid_turn):
    """The dialog can still be open: herdr can report a ready agent under it."""
    draw, asked_mid_turn.pane.draw = asked_mid_turn.pane.draw, lambda _composer: "● Working"
    asked_mid_turn.turn()
    assert asked_mid_turn.check() == 0
    asked_mid_turn.pane.draw = draw
    _the_turn_answers_only_the_task(asked_mid_turn)


def test_the_time_of_the_text_is_forgotten_with_the_next_message(desk):
    _leave_first_message_unsubmitted(desk)
    desk.pane.press_enter()
    desk.sweep()
    service = inbox_module.inbox_service
    assert service.withheld_since(T, False) == desk.now
    desk.queue("two")
    assert desk.send() == 1
    assert service.withheld_since(T, False) is None


def test_the_log_also_names_a_person_who_types_after_the_text_is_gone(desk, caplog):
    _leave_first_message_unsubmitted(desk)
    desk.queue("two")
    with caplog.at_level("INFO"):
        assert desk.send() == DELIVERY_DEFERRED
        desk.pane.press_enter()
        desk.pane.composer = "a draft"
        desk.pane.has_recent_client_input = lambda *_args: True
        assert desk.send() == DELIVERY_DEFERRED
    assert "a person used the window" in caplog.text


def test_a_second_text_keeps_the_start_time_and_its_own_item(desk):
    service = inbox_module.inbox_service
    service.note_enter_withheld(T, "one")
    first, since = service._unsubmitted[T], desk.now
    desk.now += timedelta(minutes=5)
    service.note_enter_withheld(T, "two")
    service._forget_unsubmitted(T, first)
    assert service._unsubmitted[T] == (since, "two")
