import hashlib
import threading
from test.backends.fake_hc import FakeHc, layout_with

import pytest

from cli_agent_orchestrator.backends.factory import ConfigurationError
from cli_agent_orchestrator.backends.herdr_app_backend import (
    HerdrAppBackend,
    cao_home_label,
    space_id_for,
)


@pytest.fixture
def hc():
    return FakeHc()


@pytest.fixture
def backend(hc, monkeypatch):
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.mcp_resolution.cao_server_env",
        lambda: {"CAO_API": "http://x"},
    )
    return HerdrAppBackend(herdr_app_session="cao", client=hc)


def test_space_id_is_deterministic():
    expected = "sp" + hashlib.sha256(b"cao:cao-a").hexdigest()[:32]
    assert space_id_for("cao-a") == expected
    assert space_id_for("cao-a") == space_id_for("cao-a")
    assert space_id_for("cao-b") != expected


def test_incompatible_core_is_a_configuration_error():
    with pytest.raises(ConfigurationError, match="generation 2"):
        HerdrAppBackend(client=FakeHc(generation=2))


def test_create_session_and_window_share_a_space(backend, hc, tmp_path):
    assert backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path)) == "sup"
    assert (
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path), extra_env={"FOO": "1"})
        == "w1"
    )
    runs = hc.calls_to("terminal.run")
    assert [r["name"] for r in runs] == ["cao-aaaa0001", "cao-aaaa0002"]
    for run, tid, window in zip(runs, ("aaaa0001", "aaaa0002"), ("sup", "w1")):
        assert run["no_parent"] is True and run["no_notify"] is True
        assert run["cwd"] == str(tmp_path)
        assert run["env"]["CAO_TERMINAL_ID"] == tid
        assert run["env"]["CAO_SESSION_NAME"] == "cao-a"
        labels = run["labels"]
        assert labels["herdr.space"] == space_id_for("cao-a")
        assert labels["herdr.tab"].startswith("tb") and len(labels["herdr.tab"]) == 34
        assert labels["cao.managed"] == "1"
        assert labels["cao.home"] == HOME
        assert (labels["cao.terminal_id"], labels["cao.session"], labels["cao.window"]) == (
            tid,
            "cao-a",
            window,
        )
    assert runs[1]["env"]["FOO"] == "1"
    assert runs[0]["labels"]["herdr.tab"] != runs[1]["labels"]["herdr.tab"]


def test_window_shell_is_passed_as_line(backend, hc, tmp_path):
    backend.create_session(
        "cao-a",
        "sup",
        "aaaa0001",
        str(tmp_path),
    )
    backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path), window_shell="kiro-cli chat")
    assert hc.calls_to("terminal.run")[1]["line"] == "kiro-cli chat"
    assert "line" not in hc.calls_to("terminal.run")[0]


def test_invalid_working_directory_raises(backend):
    with pytest.raises(ValueError):
        backend.create_session("cao-a", "sup", "aaaa0001", "/no/such/dir")


def test_names_written_when_app_adopted(backend, hc, tmp_path):
    sp = space_id_for("cao-a")
    hc.set_doc("herdr-app", layout_with(sp, [("tbX", "", "t1")]))
    backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
    doc = hc.docs["herdr-app"]["value"]
    assert doc["spaces"][0]["name"] == "cao-a"
    assert doc["spaces"][0]["tabs"][0]["name"] == "sup"
    # nothing else changed
    expected = layout_with(sp, [("tbX", "sup", "t1")], space_name="cao-a")
    assert doc == expected


def test_names_retry_on_conflict(backend, hc, tmp_path):
    hc.set_doc("herdr-app", layout_with(space_id_for("cao-a"), [("tbX", "", "t1")]))
    hc.conflicts_to_inject = 1
    backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
    assert hc.docs["herdr-app"]["value"]["spaces"][0]["name"] == "cao-a"
    assert len(hc.calls_to("doc.set")) == 2


def test_no_write_when_space_absent(backend, hc, tmp_path):
    backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
    assert hc.calls_to("doc.set") == []


def test_no_write_when_names_already_match(backend, hc, tmp_path):
    hc.set_doc("herdr-app", layout_with(space_id_for("cao-a"), [("tbX", "sup", "t1")], "cao-a"))
    backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
    assert hc.calls_to("doc.set") == []


def test_persistent_conflict_does_not_fail_creation(backend, hc, tmp_path, caplog):
    hc.set_doc("herdr-app", layout_with(space_id_for("cao-a"), [("tbX", "", "t1")]))
    hc.conflicts_to_inject = 99
    assert backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path)) == "sup"
    assert len(hc.calls_to("doc.set")) == 5
    assert "could not name" in caplog.text


from cli_agent_orchestrator.backends.base import (
    TerminalBackendError,
    TerminalCleanupOutcome,
    TerminalNotFoundError,
    TerminalReplyTimeoutError,
)
from cli_agent_orchestrator.constants import HC_READ_MAX_LINES
from cli_agent_orchestrator.models.terminal import TerminalStatus

HOME = cao_home_label()
FOREIGN_HOME = "f" * 16
# Variables an app terminal hands its programs; each points hc at the user's core.
CALLER_CORE_ENV = ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SCOPE", "HC_SOCKET")


def _labels(session, window, tid, home=HOME):
    return {
        "cao.managed": "1",
        "cao.home": home,
        "cao.session": session,
        "cao.window": window,
        "cao.terminal_id": tid,
        "herdr.space": space_id_for(session),
        "herdr.tab": "tb1",
    }


@pytest.fixture
def two_windows(hc):
    a = hc.add_terminal(_labels("cao-a", "sup", "aaaa0001"), name="cao-aaaa0001")
    b = hc.add_terminal(_labels("cao-a", "w1", "aaaa0002"), name="cao-aaaa0002")
    return a, b


class TestInput:
    def test_send_with_enter(self, backend, hc, two_windows):
        backend.send_keys("cao-a", "w1", "hello")
        assert hc.calls_to("terminal.send") == [{"terminal": "t2", "text": "hello", "force": True}]
        assert hc.calls_to("terminal.keys") == []

    def test_send_with_two_enters(self, backend, hc, two_windows):
        backend.send_keys("cao-a", "w1", "hello", enter_count=2)
        assert hc.calls_to("terminal.keys") == [{"terminal": "t2", "keys": ["enter"]}]

    def test_send_without_enter_presses_keys(self, backend, hc, two_windows):
        backend.send_keys("cao-a", "w1", "3", enter_count=0)
        assert hc.calls_to("terminal.keys") == [{"terminal": "t2", "keys": ["3"]}]
        assert hc.calls_to("terminal.send") == []

    def test_send_without_enter_rejects_long_text(self, backend, two_windows):
        with pytest.raises(TerminalBackendError):
            backend.send_keys("cao-a", "w1", "x" * 65, enter_count=0)

    @pytest.mark.parametrize(
        "key,expected",
        [
            ("Enter", "enter"),
            ("Escape", "esc"),
            ("C-c", "ctrl+c"),
            ("C-d", "ctrl+d"),
            ("C-u", "ctrl+u"),
            ("Down", "down"),
        ],
    )
    def test_special_keys(self, backend, hc, two_windows, key, expected):
        backend.send_special_key("cao-a", "w1", key)
        assert hc.calls_to("terminal.keys")[-1] == {"terminal": "t2", "keys": [expected]}

    def test_unknown_window(self, backend, two_windows):
        with pytest.raises(TerminalNotFoundError):
            backend.send_keys("cao-a", "nope", "x")

    @pytest.mark.parametrize(
        "text,enter_count,method",
        [("hello", 1, "terminal.send"), ("hello", 2, "terminal.send"), ("3", 0, "terminal.keys")],
    )
    def test_pre_write_hook_fires_once_before_the_first_write(
        self, backend, hc, two_windows, text, enter_count, method
    ):
        """hc types inside one call, so the hook runs immediately before it (#709)."""
        writes_at_hook_time = []

        def hook():
            writes_at_hook_time.append(
                len(hc.calls_to("terminal.send")) + len(hc.calls_to("terminal.keys"))
            )

        backend.send_keys("cao-a", "w1", text, enter_count=enter_count, pre_write_hook=hook)

        assert writes_at_hook_time == [0]
        assert len(hc.calls_to(method)) >= 1

    def test_pre_write_hook_not_called_when_nothing_is_written(self, backend, hc, two_windows):
        fired = []

        def hook():
            fired.append(True)

        backend.send_keys("cao-a", "w1", "", enter_count=0, pre_write_hook=hook)
        with pytest.raises(TerminalNotFoundError):
            backend.send_keys("cao-a", "nope", "x", pre_write_hook=hook)

        assert fired == []
        assert hc.calls_to("terminal.send") == [] and hc.calls_to("terminal.keys") == []


def _fail_send_with(hc, monkeypatch, error):
    """Make herdr-core answer terminal.send with ``error``; other calls are unchanged."""
    real = hc.call

    def call(method, params=None, timeout=10.0):
        if method == "terminal.send":
            hc.calls.append((method, dict(params or {})))
            raise error
        return real(method, params, timeout)

    monkeypatch.setattr(hc, "call", call)


def _fail_keys_with(hc, monkeypatch, error):
    """Make herdr-core answer terminal.keys with ``error``; other calls are unchanged."""
    real = hc.call

    def call(method, params=None, timeout=10.0):
        if method == "terminal.keys":
            hc.calls.append((method, dict(params or {})))
            raise error
        return real(method, params, timeout)

    monkeypatch.setattr(hc, "call", call)


class TestInputNotSent:
    """reply-delivery-failure D4: send_keys says when nothing can have been typed.

    ``InputNotSentError`` and ``HcNotSentError`` are looked up on their modules
    in each test so each test fails on its own until the names exist.
    """

    @staticmethod
    def _not_sent():
        from cli_agent_orchestrator.backends import base

        return base.InputNotSentError

    @pytest.mark.parametrize("kind", ["unavailable", "invalid_params", "not_found"])
    def test_send_refused_before_typing_is_not_sent(
        self, backend, hc, two_windows, monkeypatch, kind
    ):
        # Arrange
        from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

        cause = HcRpcError(kind, "terminal.send refused")
        _fail_send_with(hc, monkeypatch, cause)

        # Act
        with pytest.raises(self._not_sent()) as raised:
            backend.send_keys("cao-a", "w1", "hello")

        # Assert
        assert raised.value.__cause__ is cause
        assert hc.calls_to("terminal.keys") == [], "no Enter after a send that typed nothing"

    def test_send_error_of_another_kind_is_not_not_sent(
        self, backend, hc, two_windows, monkeypatch
    ):
        from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

        cause = HcRpcError("internal", "input.rs failed mid-write")
        _fail_send_with(hc, monkeypatch, cause)
        with pytest.raises(HcRpcError) as raised:
            backend.send_keys("cao-a", "w1", "hello")
        assert raised.value is cause
        assert not isinstance(raised.value, self._not_sent())

    def test_send_request_never_written_is_not_sent(self, backend, hc, two_windows, monkeypatch):
        """Spec scenario "Send request never written"."""
        from cli_agent_orchestrator.clients import hc_rpc

        cause = hc_rpc.HcNotSentError("herdr-core unreachable for terminal.send")
        _fail_send_with(hc, monkeypatch, cause)
        with pytest.raises(self._not_sent()) as raised:
            backend.send_keys("cao-a", "w1", "hello")
        assert raised.value.__cause__ is cause

    def test_send_request_lost_after_write_is_not_not_sent(
        self, backend, hc, two_windows, monkeypatch
    ):
        """Spec scenario "Send request lost after it was written"."""
        cause = TerminalBackendError("herdr-core lost terminal.send: herdr-core sent nothing")
        _fail_send_with(hc, monkeypatch, cause)
        with pytest.raises(TerminalBackendError) as raised:
            backend.send_keys("cao-a", "w1", "hello")
        assert raised.value is cause
        assert not isinstance(raised.value, self._not_sent())

    @pytest.mark.parametrize("cannot_start", ["popen_oserror", "no_hc_binary"])
    def test_input_connection_that_cannot_start_is_not_sent(
        self, backend, two_windows, monkeypatch, cannot_start
    ):
        """Spec scenario "Send request never written", through a real HcRpcClient."""
        from cli_agent_orchestrator.clients import hc_rpc

        if cannot_start == "popen_oserror":

            def no_process(*_args, **_kwargs):
                raise OSError(24, "Too many open files")

            monkeypatch.setattr(hc_rpc.subprocess, "Popen", no_process)
        else:
            monkeypatch.setattr(hc_rpc.shutil, "which", lambda _name: None)
        monkeypatch.setattr(backend, "_input", lambda _address: hc_rpc.HcRpcClient("cao"))

        with pytest.raises(self._not_sent()) as raised:
            backend.send_keys("cao-a", "w1", "hello")

        assert isinstance(raised.value.__cause__, hc_rpc.HcNotSentError)

    def test_terminal_lookup_failure_is_not_sent(self, backend, hc, two_windows):
        hc.fail_methods.add("terminal.list")
        with pytest.raises(self._not_sent()):
            backend.send_keys("cao-a", "w1", "hello")
        assert hc.calls_to("terminal.send") == []

    def test_unknown_window_keeps_terminal_not_found(self, backend, two_windows):
        with pytest.raises(TerminalNotFoundError) as raised:
            backend.send_keys("cao-a", "nope", "x")
        assert not isinstance(raised.value, self._not_sent())

    def test_enter_failure_after_the_paste_is_not_not_sent(self, backend, hc, two_windows):
        hc.fail_methods.add("terminal.keys")
        with pytest.raises(TerminalBackendError) as raised:
            backend.send_keys("cao-a", "w1", "hello", enter_count=2)
        assert not isinstance(raised.value, self._not_sent())
        assert len(hc.calls_to("terminal.send")) == 1, "the paste itself went through"

    # --- send_special_key: the same mapping, for the one-key terminal.keys call ---

    @pytest.mark.parametrize("kind", ["invalid_params", "not_found"])
    def test_key_refused_before_typing_is_not_sent(
        self, backend, hc, two_windows, monkeypatch, kind
    ):
        """A key name hc rejects, or a terminal that is gone, types nothing."""
        from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

        cause = HcRpcError(kind, "terminal.keys refused")
        _fail_keys_with(hc, monkeypatch, cause)
        with pytest.raises(self._not_sent()) as raised:
            backend.send_special_key("cao-a", "w1", "Enter")
        assert raised.value.__cause__ is cause
        assert len(hc.calls_to("terminal.keys")) == 1

    def test_key_request_never_written_is_not_sent(self, backend, hc, two_windows, monkeypatch):
        from cli_agent_orchestrator.clients import hc_rpc

        cause = hc_rpc.HcNotSentError("herdr-core unreachable for terminal.keys")
        _fail_keys_with(hc, monkeypatch, cause)
        with pytest.raises(self._not_sent()) as raised:
            backend.send_special_key("cao-a", "w1", "Enter")
        assert raised.value.__cause__ is cause

    def test_key_terminal_lookup_failure_is_not_sent(self, backend, hc, two_windows):
        hc.fail_methods.add("terminal.list")
        with pytest.raises(self._not_sent()):
            backend.send_special_key("cao-a", "w1", "Enter")
        assert hc.calls_to("terminal.keys") == []

    def test_key_for_an_unknown_window_keeps_terminal_not_found(self, backend, hc, two_windows):
        with pytest.raises(TerminalNotFoundError) as raised:
            backend.send_special_key("cao-a", "nope", "Enter")
        assert not isinstance(raised.value, self._not_sent())
        assert hc.calls_to("terminal.keys") == []

    @pytest.mark.parametrize("kind", ["unavailable", "internal"])
    def test_key_error_of_another_kind_is_not_not_sent(
        self, backend, hc, two_windows, monkeypatch, kind
    ):
        """Only a kind known to type nothing for a key maps; the rest may have been typed.

        ``unavailable`` is pinned here on purpose: herdr-core is known to give it for
        ``terminal.send`` (a send that waits on a fresh terminal), and nothing shows it for
        ``terminal.keys``. Mapping it is a decision for whoever can check herdr-core.
        """
        from cli_agent_orchestrator.clients.hc_rpc import HcRpcError

        cause = HcRpcError(kind, "terminal.keys failed")
        _fail_keys_with(hc, monkeypatch, cause)
        with pytest.raises(HcRpcError) as raised:
            backend.send_special_key("cao-a", "w1", "Enter")
        assert raised.value is cause
        assert not isinstance(raised.value, self._not_sent())

    def test_key_request_lost_after_write_is_not_not_sent(
        self, backend, hc, two_windows, monkeypatch
    ):
        cause = TerminalBackendError("herdr-core lost terminal.keys: herdr-core sent nothing")
        _fail_keys_with(hc, monkeypatch, cause)
        with pytest.raises(TerminalBackendError) as raised:
            backend.send_special_key("cao-a", "w1", "Enter")
        assert raised.value is cause
        assert not isinstance(raised.value, self._not_sent())

    def test_key_that_times_out_is_not_not_sent(self, backend, hc, two_windows, monkeypatch):
        cause = TimeoutError("terminal.keys timed out")
        _fail_keys_with(hc, monkeypatch, cause)
        with pytest.raises(TimeoutError) as raised:
            backend.send_special_key("cao-a", "w1", "Enter")
        assert raised.value is cause


class TestOutput:
    def test_history_caps_lines(self, backend, hc, two_windows):
        two_windows[1]["text"] = "hi"
        assert backend.get_history("cao-a", "w1", tail_lines=200) == "hi"
        backend.get_history("cao-a", "w1", tail_lines=10**6)
        backend.get_history("cao-a", "w1", full_history=True)
        backend.get_history("cao-a", "w1", visible_only=True)
        lines = [c["lines"] for c in hc.calls_to("terminal.read")]
        assert lines == [200, HC_READ_MAX_LINES, HC_READ_MAX_LINES, 0]

    def test_history_reads_the_terminal_that_gets_the_input(self, backend, two_windows):
        """So ``input_pane`` changes nothing here."""
        two_windows[1]["text"] = "hi"
        assert backend.get_history("cao-a", "w1", input_pane=True) == "hi"

    def test_history_does_not_retry_a_reply_timeout(self, backend, hc, two_windows, monkeypatch):
        call = hc.call

        def lose_first_read(method, params=None, timeout=10.0):
            result = call(method, params, timeout)
            if method == "terminal.read" and len(hc.calls_to(method)) == 1:
                raise TerminalReplyTimeoutError("herdr-core lost terminal.read")
            return result

        monkeypatch.setattr(hc, "call", lose_first_read)
        with pytest.raises(TerminalReplyTimeoutError, match="lost terminal.read"):
            backend.get_history("cao-a", "w1")
        assert len(hc.calls_to("terminal.read")) == 1

    def test_cwd_and_command_from_foreground(self, backend, two_windows):
        two_windows[1]["foreground"] = {"name": "kiro-cli", "cwd": "/repo", "argv": ["kiro-cli"]}
        assert backend.get_pane_working_directory("cao-a", "w1") == "/repo"
        assert backend.get_pane_current_command("cao-a", "w1") == "kiro-cli"

    def test_cwd_falls_back_to_launch_cwd(self, backend, two_windows):
        two_windows[1]["foreground"] = None
        assert backend.get_pane_working_directory("cao-a", "w1") == "/tmp"

    def test_pipe_pane_is_a_noop(self, backend, hc, two_windows):
        before = len(hc.calls)
        backend.pipe_pane("cao-a", "w1", "/tmp/x")
        backend.stop_pipe_pane("cao-a", "w1")
        assert len(hc.calls) == before


class TestLifecycle:
    def test_session_exists_and_list(self, backend, two_windows):
        assert backend.session_exists("cao-a") is True
        assert backend.session_exists("cao-b") is False
        assert backend.list_sessions() == [{"id": "cao-a", "name": "cao-a", "status": "active"}]

    def test_strict_raises_on_failure(self, backend, hc):
        hc.fail_methods.add("terminal.list")
        assert backend.session_exists("cao-a") is False
        with pytest.raises(TerminalBackendError):
            backend.session_exists_strict("cao-a")

    def test_kill_window(self, backend, hc, two_windows):
        assert backend.kill_window("cao-a", "w1") is True
        assert "t2" not in hc.terminals
        assert backend.kill_window("cao-a", "w1") is False

    def test_kill_session_removes_space(self, backend, hc, two_windows):
        sp = space_id_for("cao-a")
        doc = layout_with(sp, [("tbA", "sup", "t1")], "cao-a")
        doc["spaces"].append({"id": "spOther", "name": "mine", "tabs": []})
        hc.set_doc("herdr-app", doc)
        assert backend.kill_session("cao-a") is True
        assert hc.terminals == {}
        assert [s["id"] for s in hc.docs["herdr-app"]["value"]["spaces"]] == ["spOther"]

    def test_kill_session_that_survives_is_not_confirmed(self, backend, hc, two_windows):
        sp = space_id_for("cao-a")
        hc.set_doc("herdr-app", layout_with(sp, [("tbA", "sup", "t1")], "cao-a"))
        hc.unkillable.add("t2")
        assert backend.kill_session("cao-a") is False
        assert "t2" in hc.terminals
        # The space stays while one of its terminals is still live.
        assert [s["id"] for s in hc.docs["herdr-app"]["value"]["spaces"]] == [sp]

    def test_kill_missing_session(self, backend):
        assert backend.kill_session("cao-x") is False


class TestExactCleanup:
    def test_one_match_deleted(self, backend, hc, two_windows):
        r = backend.cleanup_terminal_exact("aaaa0002")
        assert r.outcome == TerminalCleanupOutcome.DELETED and "t2" not in hc.terminals

    def test_survivor_is_still_present_not_deleted(self, backend, hc, two_windows):
        hc.unkillable.add("t2")
        r = backend.cleanup_terminal_exact("aaaa0002")
        assert r.outcome == TerminalCleanupOutcome.STILL_PRESENT
        assert not r.reclaimed

    def test_absent(self, backend, two_windows):
        assert backend.cleanup_terminal_exact("ffff0000").outcome == TerminalCleanupOutcome.ABSENT

    def test_ambiguous_is_unknown(self, backend, hc, two_windows):
        hc.add_terminal(_labels("cao-a", "w9", "aaaa0002"))
        assert backend.cleanup_terminal_exact("aaaa0002").outcome == TerminalCleanupOutcome.UNKNOWN
        assert len(hc.calls_to("terminal.kill")) == 0

    def test_prove_only(self, backend, hc, two_windows):
        r = backend.cleanup_terminal_exact("aaaa0002", close=False)
        assert r.outcome == TerminalCleanupOutcome.STILL_PRESENT and "t2" in hc.terminals

    def test_lookup_failure_is_unknown(self, backend, hc):
        hc.fail_methods.add("terminal.list")
        assert backend.cleanup_terminal_exact("aaaa0002").outcome == TerminalCleanupOutcome.UNKNOWN


class TestStatusAndAttach:
    @pytest.mark.parametrize(
        "state,expected",
        [
            ("working", TerminalStatus.PROCESSING),
            ("blocked", TerminalStatus.WAITING_USER_ANSWER),
            ("done", TerminalStatus.COMPLETED),
            ("idle", TerminalStatus.IDLE),
            # herdr-core keeps `error` after a failed turn while the agent is
            # back at its prompt; ERROR would refuse all input, so the
            # provider's screen analysis decides instead.
            ("error", None),
            ("thinking", None),
        ],
    )
    def test_native_status(self, backend, two_windows, state, expected):
        two_windows[1]["status"] = {"app": "kiro-cli", "state": state}
        assert backend.get_native_status("cao-a", "w1") == expected

    def test_no_report_is_none(self, backend, two_windows):
        assert backend.get_native_status("cao-a", "w1") is None

    def test_event_inbox_and_pane_id(self, backend, two_windows):
        assert backend.supports_event_inbox() is True
        assert backend.get_pane_id("aaaa0002", "cao-a", "w1") == "t2"

    def test_web_attach_argv(self, backend, two_windows, monkeypatch):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.herdr_app_backend.hc_binary", lambda: "/opt/bin/hc"
        )
        assert backend.prepare_web_attach("cao-a", "w1") == [
            "env",
            "-u",
            "HC_TERMINAL_ID",
            "-u",
            "HC_TERMINAL_SOCKET",
            "-u",
            "HC_SCOPE",
            "-u",
            "HC_SOCKET",
            "HC_SESSION=cao",
            "/opt/bin/hc",
            "attach",
            "t2",
        ]

    def test_web_attach_child_does_not_see_the_callers_core(
        self, backend, two_windows, monkeypatch, tmp_path
    ):
        # The browser PTY inherits cao-server's environment (api/main.py
        # _build_pty_env); run the argv with a stand-in hc that prints its env.
        import subprocess

        fake = tmp_path / "hc"
        fake.write_text("#!/bin/sh\nenv\n")
        fake.chmod(0o755)
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.herdr_app_backend.hc_binary", lambda: str(fake)
        )
        argv = backend.prepare_web_attach("cao-a", "w1")
        inherited = {
            "PATH": "/usr/bin:/bin",
            "HC_SESSION": "default",
            **{k: "/run/user/default.sock" for k in CALLER_CORE_ENV},
        }
        out = subprocess.run(argv, env=inherited, capture_output=True, text=True, check=True)
        seen = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
        assert seen["HC_SESSION"] == "cao"
        assert not set(CALLER_CORE_ENV) & set(seen)

    def test_attach_session_execs_hc(self, backend, two_windows, monkeypatch):
        for key in CALLER_CORE_ENV:
            monkeypatch.setenv(key, "/run/user/default.sock")
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.herdr_app_backend.hc_binary", lambda: "/opt/bin/hc"
        )
        seen = {}
        monkeypatch.setattr(
            "os.execvpe", lambda f, argv, env: seen.update(file=f, argv=argv, env=env)
        )
        backend.attach_session("cao-a")
        assert seen["file"] == "/opt/bin/hc"
        assert seen["argv"] == ["/opt/bin/hc", "attach", "t1"]
        assert seen["env"]["HC_SESSION"] == "cao"
        assert not set(CALLER_CORE_ENV) & set(seen["env"])


class TestInputDeviations:
    """Behavior measured live on hc 0.1.21 that the plan did not cover."""

    def test_space_is_named_space(self, backend, hc, two_windows):
        # hc rejects " " as a key name; it calls it "space".
        backend.send_keys("cao-a", "w1", "a b", enter_count=0)
        assert hc.calls_to("terminal.keys") == [{"terminal": "t2", "keys": ["a", "space", "b"]}]

    def test_empty_text_without_enter_sends_nothing(self, backend, hc, two_windows):
        backend.send_keys("cao-a", "w1", "", enter_count=0)
        assert hc.calls_to("terminal.keys") == []

    def test_input_calls_allow_a_draft_wait(self, backend, hc, two_windows, monkeypatch):
        # terminal.send / terminal.keys wait for a person's draft (up to ~60 s),
        # so they must not use the 10 s default request timeout.
        timeouts = {}
        real_call = hc.call

        def spy(method, params=None, timeout=10.0):
            timeouts[method] = timeout
            return real_call(method, params, timeout)

        monkeypatch.setattr(hc, "call", spy)
        backend.send_keys("cao-a", "w1", "hello", enter_count=2)
        backend.send_special_key("cao-a", "w1", "Escape")
        assert timeouts["terminal.send"] > 60 and timeouts["terminal.keys"] > 60
        assert timeouts["terminal.list"] == 10.0


def test_server_env_drops_blocked_keys(monkeypatch):
    """CAO-started cores do not hand provider-session vars to agent terminals."""
    from cli_agent_orchestrator.backends import herdr_app_backend as mod

    seen = {}

    class _Client:
        def __init__(self, session):
            pass

        def start_server(self, drop_env=None):
            seen["drop"] = drop_env

        def hello(self):
            return {}

    monkeypatch.setattr(mod, "HcRpcClient", _Client)
    HerdrAppBackend("cao")
    assert seen["drop"]("CLAUDECODE") is True
    assert seen["drop"]("CODEX_HOME") is True
    assert seen["drop"]("CLAUDE_CODE_USE_BEDROCK") is False
    # The core's own environment is the operator's: PATH etc. stay.
    assert seen["drop"]("PATH") is False
    assert seen["drop"]("AWS_PROFILE") is False


class TestInputConnection:
    """terminal.send / terminal.keys run on one connection per terminal."""

    class PlainModeFakeHc(FakeHc):
        """One request at a time, like a plain `hc connect` (server.rs ``connection``).

        ``hold`` is an address whose terminal.send waits for ``release``, as
        herdr-core holds a send while a person has a draft in that terminal.
        """

        def __init__(self, core, hold=None, release=None, holding=None):
            super().__init__()
            self.terminals = core.terminals  # one core, many connections
            self._lock = threading.Lock()
            self.hold, self.release, self.holding = hold, release, holding

        def call(self, method, params=None, timeout=10.0):
            with self._lock:
                if method == "terminal.send" and (params or {}).get("terminal") == self.hold:
                    self.holding.set()
                    assert self.release.wait(10), "test never released the send"
                return super().call(method, params, timeout)

    @pytest.fixture
    def plain(self, hc, monkeypatch):
        """A backend whose input connections are PlainModeFakeHc; t2's send is held."""
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.mcp_resolution.cao_server_env", lambda: {}
        )
        release, holding = threading.Event(), threading.Event()
        made = []

        def factory():
            made.append(self.PlainModeFakeHc(hc, hold="t2", release=release, holding=holding))
            return made[-1]

        backend = HerdrAppBackend("cao", client=hc, input_client_factory=factory)
        yield backend, made, release, holding
        release.set()

    def test_held_send_does_not_delay_another_terminals_input(self, hc, two_windows, plain):
        """A draft held on terminal A (w1, t2) must not hold keys or a send to B (sup, t1)."""
        backend, made, release, holding = plain
        held = threading.Thread(target=backend.send_keys, args=("cao-a", "w1", "to A"))
        held.start()
        try:
            assert holding.wait(5), "the send to A never reached the core"
            done = threading.Event()

            def to_b():
                backend.send_special_key("cao-a", "sup", "Enter")
                backend.send_keys("cao-a", "sup", "to B")
                backend.send_keys("cao-a", "sup", "y", enter_count=0)
                done.set()

            threading.Thread(target=to_b, daemon=True).start()
            assert done.wait(2), "input to B waited behind A's held terminal.send"
            assert held.is_alive(), "A's send must still be held while B's input went in"
            b_conn = [c for c in made if c.calls_to("terminal.keys")]
            assert len(b_conn) == 1
            assert b_conn[0].calls_to("terminal.send") == [
                {"terminal": "t1", "text": "to B", "force": True}
            ]
        finally:
            release.set()
            held.join(5)
        assert not held.is_alive()
        assert len(made) == 2  # one connection per terminal address
        assert hc.calls_to("terminal.send") == [] and hc.calls_to("terminal.keys") == []

    def test_slow_send_does_not_block_status_lookup(self, hc, two_windows, plain):
        backend, _, release, holding = plain
        two_windows[1]["status"] = {"app": "kiro-cli", "state": "working"}
        sender = threading.Thread(target=backend.send_keys, args=("cao-a", "w1", "hi"))
        sender.start()
        try:
            assert holding.wait(5)
            result = {}
            looker = threading.Thread(
                target=lambda: result.update(s=backend.get_native_status("cao-a", "w1"))
            )
            looker.start()
            looker.join(2)
            assert not looker.is_alive(), "status lookup waited behind terminal.send"
            assert result["s"] == TerminalStatus.PROCESSING
        finally:
            release.set()
            sender.join(5)

    def test_same_terminal_reuses_its_connection(self, backend, hc, two_windows):
        made = []
        backend._input_factory = lambda: made.append(FakeHc()) or made[-1]
        backend._input("t2")
        backend._input("t2")
        backend._input("t1")
        assert len(made) == 2 and backend.input_connection_count() == 2

    def test_injected_client_doubles_as_input_client(self, backend, hc):
        assert backend._input("t1") is hc and backend._input("t2") is hc
        backend.release_input("t1")
        assert not hc.closed, "an injected shared client is the test's, never closed"

    def test_default_input_client_is_a_lazy_connection_per_terminal(self, monkeypatch):
        from cli_agent_orchestrator.backends import herdr_app_backend as mod

        made = []

        class _Client:
            def __init__(self, session):
                self.session = session
                made.append(self)

            def start_server(self, drop_env=None):
                pass

            def hello(self):
                return {}

        monkeypatch.setattr(mod, "HcRpcClient", _Client)
        backend = HerdrAppBackend("cao-x")
        assert len(made) == 1
        first = backend._input("t1")
        assert len(made) == 2 and first is not made[0] and first.session == "cao-x"
        assert backend._input("t1") is first and len(made) == 2
        assert backend._input("t2") is not first and len(made) == 3


class TestInputConnectionLifetime:
    """Each input connection is an `hc connect` child: none outlive their terminal."""

    @pytest.fixture
    def conns(self, backend, hc):
        made = {}

        def factory():
            c = FakeHc()
            c.terminals = hc.terminals
            made[len(made)] = c
            return c

        backend._input_factory = factory
        return made

    def _open(self, backend, hc, address):
        return backend._input(address)

    def test_kill_window_closes_its_input_connection(self, backend, hc, two_windows, conns):
        a, b = self._open(backend, hc, "t1"), self._open(backend, hc, "t2")
        assert backend.kill_window("cao-a", "w1")
        assert b.closed and not a.closed
        assert backend.input_connection_count() == 1

    def test_exact_cleanup_and_kill_session_close_input(self, backend, hc, two_windows, conns):
        a, b = self._open(backend, hc, "t1"), self._open(backend, hc, "t2")
        assert backend.cleanup_terminal_exact("aaaa0002").outcome.name == "DELETED"
        assert b.closed and not a.closed
        assert backend.kill_session("cao-a")
        assert a.closed and backend.input_connection_count() == 0

    def test_terminal_that_ended_on_its_own_is_pruned(self, backend, hc, two_windows, conns):
        a, b = self._open(backend, hc, "t1"), self._open(backend, hc, "t2")
        two_windows[1]["state"] = "finished"  # ended without CAO killing it
        backend.sync_layout_names()
        assert b.closed and not a.closed
        assert backend.input_connection_count() == 1

    def test_prune_spares_a_connection_newer_than_its_listing(self, backend, hc, conns):
        """A terminal created while a listing ran is missing from it, but alive."""
        epoch = next(backend._input_epoch)
        new = backend._input("t5")
        backend._prune_inputs(set(), epoch)
        assert not new.closed and backend.input_connection_count() == 1

    def test_close_inputs_closes_all_and_later_input_reopens(self, backend, hc, two_windows, conns):
        a, b = self._open(backend, hc, "t1"), self._open(backend, hc, "t2")
        backend.close_inputs()
        assert a.closed and b.closed and backend.input_connection_count() == 0
        backend.send_special_key("cao-a", "sup", "Enter")
        assert backend.input_connection_count() == 1


class TestServerIdentity:
    """Two cao-servers with different CAO homes can share one core."""

    def test_home_label_hashes_the_resolved_home(self, monkeypatch, tmp_path):
        from cli_agent_orchestrator import constants

        monkeypatch.setattr(constants, "CAO_HOME_DIR", tmp_path / "x" / ".." / "home")
        expected = hashlib.sha256(str((tmp_path / "home").resolve()).encode()).hexdigest()[:16]
        assert cao_home_label() == expected and len(expected) == 16

    @pytest.fixture
    def mixed(self, hc, two_windows):
        foreign = hc.add_terminal(_labels("cao-a", "w1", "aaaa0002", FOREIGN_HOME))
        other = hc.add_terminal(_labels("cao-z", "sup", "zzzz0001", FOREIGN_HOME))
        return foreign, other

    def test_foreign_terminals_are_invisible(self, backend, mixed):
        assert backend.session_exists("cao-z") is False
        assert backend.list_sessions() == [{"id": "cao-a", "name": "cao-a", "status": "active"}]
        assert {t["address"] for t in backend.list_managed()} == {"t1", "t2"}
        assert backend.get_pane_id("aaaa0002") == "t2"
        assert backend.cleanup_terminal_exact("zzzz0001").outcome == TerminalCleanupOutcome.ABSENT

    def test_list_managed_can_include_finished_records(self, backend, hc, mixed):
        hc.terminals["t2"]["state"] = "finished"
        assert {t["address"] for t in backend.list_managed()} == {"t1"}
        found = backend.list_managed(include_finished=True)
        assert {t["address"] for t in found} == {"t1", "t2"}
        assert hc.calls_to("terminal.list")[-1]["all"] is True
        assert "all" not in hc.calls_to("terminal.list")[-2]

    def test_exact_cleanup_is_not_ambiguous_across_homes(self, backend, hc, mixed):
        r = backend.cleanup_terminal_exact("aaaa0002")
        assert r.outcome == TerminalCleanupOutcome.DELETED
        assert "t2" not in hc.terminals and mixed[0]["address"] in hc.terminals

    def test_kill_session_spares_foreign_terminals_and_shared_space(self, backend, hc, mixed):
        sp = space_id_for("cao-a")
        hc.set_doc("herdr-app", layout_with(sp, [("tbA", "sup", "t1")], "cao-a"))
        assert backend.kill_session("cao-a") is True
        assert set(hc.terminals) == {mixed[0]["address"], mixed[1]["address"]}
        # The other server still has a terminal in that space: keep it.
        assert [s["id"] for s in hc.docs["herdr-app"]["value"]["spaces"]] == [sp]
        assert backend.kill_session("cao-z") is False

    def test_kill_window_and_input_ignore_foreign(self, backend, hc, mixed):
        backend.send_keys("cao-a", "w1", "hi")
        assert hc.calls_to("terminal.send")[0]["terminal"] == "t2"
        assert backend.kill_window("cao-z", "sup") is False

    def test_naming_leaves_the_users_spaces_and_tabs_alone(self, backend, hc, two_windows):
        sp = space_id_for("cao-a")
        doc = layout_with(sp, [("tbA", "", "t1"), ("tbU", "my notes", "t77")], "")
        user_space = layout_with("spUser", [("tbV", "logs", "t78")], "work")["spaces"][0]
        doc["spaces"].insert(0, user_space)
        hc.set_doc("herdr-app", doc)
        backend.sync_layout_names()
        after = hc.docs["herdr-app"]["value"]["spaces"]
        assert after[0] == user_space  # the user's own space, untouched
        assert after[1]["name"] == "cao-a"
        assert [t["name"] for t in after[1]["tabs"]] == ["sup", "my notes"]

    def test_names_the_space_before_the_app_places_the_tab(self, backend, hc, two_windows):
        # The app has adopted the session's space but not yet the CAO tab: the
        # space is named now, the tab on the next pass (same rule as the inbox).
        sp = space_id_for("cao-a")
        hc.set_doc("herdr-app", layout_with(sp, [("tbU", "mine", "t77")], ""))
        backend.sync_layout_names()
        space = hc.docs["herdr-app"]["value"]["spaces"][0]
        assert space["name"] == "cao-a"
        assert [t["name"] for t in space["tabs"]] == ["mine"]

    def test_naming_ignores_foreign_terminals(self, backend, hc, tmp_path):
        sp = space_id_for("cao-q")
        foreign = hc.add_terminal(_labels("cao-q", "theirs", "qqqq0001", FOREIGN_HOME))
        hc.set_doc("herdr-app", layout_with(sp, [("tbF", "", foreign["address"])]))
        backend.sync_layout_names()
        assert hc.calls_to("doc.set") == []


class TestTabOrder:
    """The app inserts an adopted tab after the selected one; CAO restores creation order."""

    @pytest.fixture
    def three(self, backend, tmp_path, monkeypatch):
        for window, tid in (("sup", "aaaa0001"), ("w1", "aaaa0002"), ("w2", "aaaa0003")):
            backend.create_window("cao-a", window, tid, str(tmp_path))
        rows = [{"id": "aaaa0001"}, {"id": "aaaa0002"}, {"id": "aaaa0003"}]
        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.list_terminals_by_session",
            lambda session: rows if session == "cao-a" else [],
        )
        return rows

    def _tab_names(self, hc):
        return [t["name"] for t in hc.docs["herdr-app"]["value"]["spaces"][0]["tabs"]]

    def test_new_tabs_move_to_the_end(self, backend, hc, three):
        # what the app does today: newest worker right after the conductor
        hc.set_doc(
            "herdr-app",
            layout_with(
                space_id_for("cao-a"), [("tbA", "", "t1"), ("tbC", "", "t3"), ("tbB", "", "t2")]
            ),
        )
        backend.sync_layout_names()
        assert self._tab_names(hc) == ["sup", "w1", "w2"]

    def test_no_write_when_already_ordered(self, backend, hc, three):
        hc.set_doc(
            "herdr-app",
            layout_with(
                space_id_for("cao-a"),
                [("tbA", "sup", "t1"), ("tbB", "w1", "t2"), ("tbC", "w2", "t3")],
                "cao-a",
            ),
        )
        writes = len(hc.calls_to("doc.set"))
        backend.sync_layout_names()
        assert len(hc.calls_to("doc.set")) == writes

    def test_unknown_tab_goes_last_and_registry_failure_skips_ordering(
        self, backend, hc, three, monkeypatch
    ):
        hc.set_doc(
            "herdr-app",
            layout_with(
                space_id_for("cao-a"),
                [("tbU", "mine", "t99"), ("tbB", "", "t2"), ("tbA", "", "t1")],
            ),
        )
        backend.sync_layout_names()
        # the tab CAO does not own keeps its slot; CAO's tabs fill the others in order
        assert self._tab_names(hc) == ["mine", "sup", "w1"]

        def boom(session):
            raise RuntimeError("db down")

        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.list_terminals_by_session", boom
        )
        hc.set_doc(
            "herdr-app",
            layout_with(
                space_id_for("cao-a"), [("tbB", "w1", "t2"), ("tbA", "sup", "t1")], "cao-a"
            ),
        )
        backend.sync_layout_names()
        assert self._tab_names(hc) == ["w1", "sup"]  # names still synced, order left alone

    def test_grouped_by_parent(self, backend, hc, tmp_path, monkeypatch):
        # creation order: sup, w1 (by sup), w2 (by sup), w1b (by w1), cli (no caller)
        spec = [
            ("sup", "aaaa0001", None),
            ("w1", "aaaa0002", "aaaa0001"),
            ("w2", "aaaa0003", "aaaa0001"),
            ("w1b", "aaaa0004", "aaaa0002"),
            ("cli", "aaaa0005", None),
        ]
        for window, tid, _ in spec:
            backend.create_window("cao-a", window, tid, str(tmp_path))
        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.list_terminals_by_session",
            lambda session: [{"id": tid} for _, tid, _ in spec],
        )
        callers = {tid: caller for _, tid, caller in spec}
        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.get_terminal_metadata",
            lambda tid: {"caller_id": callers.get(tid)},
        )
        # the app's order: every new tab right after the selected conductor
        hc.set_doc(
            "herdr-app",
            layout_with(
                space_id_for("cao-a"),
                [
                    ("tb1", "", "t1"),
                    ("tb5", "", "t5"),
                    ("tb4", "", "t4"),
                    ("tb3", "", "t3"),
                    ("tb2", "", "t2"),
                ],
            ),
        )
        backend.sync_layout_names()
        assert self._tab_names(hc) == ["sup", "w1", "w1b", "w2", "cli"]


class TestTwoServersOneSpace:
    """Two cao-servers (different homes) that share a session name must not undo each other."""

    def test_sorting_reaches_a_fixed_point(self, hc, monkeypatch, tmp_path):
        from cli_agent_orchestrator import constants

        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.mcp_resolution.cao_server_env", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.clients.database.get_terminal_metadata",
            lambda tid: {"caller_id": None},
        )
        servers = {}
        for name, ids in (("A", ("aaaa0001", "aaaa0002")), ("B", ("bbbb0001", "bbbb0002"))):
            monkeypatch.setattr(constants, "CAO_HOME_DIR", tmp_path / name)
            servers[name] = (HerdrAppBackend(herdr_app_session="cao", client=hc), ids)
        space = space_id_for("cao-a")
        for name, (backend, ids) in servers.items():
            for window, tid in zip(("sup", "w1"), ids):
                hc.add_terminal(_labels("cao-a", f"{name}-{window}", tid, backend.home_label))
        # tabs interleaved and each server's pair reversed: both servers have work to do
        hc.set_doc(
            "herdr-app",
            layout_with(
                space,
                [("tb4", "", "t4"), ("tb2", "", "t2"), ("tb3", "", "t3"), ("tb1", "", "t1")],
            ),
        )

        def sync(name):
            backend, ids = servers[name]
            monkeypatch.setattr(
                "cli_agent_orchestrator.clients.database.list_terminals_by_session",
                lambda session: [{"id": i} for i in ids],
            )
            backend.sync_layout_names()

        for _ in range(3):
            sync("A")
            sync("B")
        settled = len(hc.calls_to("doc.set"))
        for _ in range(4):
            sync("A")
            sync("B")
        assert len(hc.calls_to("doc.set")) == settled  # no further writes
        order = [t["name"] for t in hc.docs["herdr-app"]["value"]["spaces"][0]["tabs"]]
        # each server's tabs are in its own creation order, in the slots they started in
        assert order.index("A-sup") < order.index("A-w1")
        assert order.index("B-sup") < order.index("B-w1")
