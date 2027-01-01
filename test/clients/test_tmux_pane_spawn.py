"""A terminal may live as a pane among siblings, and stay addressable.

Window mode gives every terminal its own window, so the window's name is the
terminal's name. Pane mode puts several terminals in one window, where that
name no longer distinguishes them -- each pane carries its own mark instead.
These tests pin the resolution, so a message meant for one agent cannot be
delivered to whichever pane happens to be focused.
"""

import time
from unittest.mock import MagicMock, call, patch

import pytest
from libtmux.constants import PaneDirection
from libtmux.exc import LibTmuxException

from cli_agent_orchestrator.clients.tmux import TERMINAL_MARK_OPTION


@pytest.fixture
def tmux():
    with patch("cli_agent_orchestrator.clients.tmux.libtmux") as mock_libtmux:
        mock_server = MagicMock()
        mock_libtmux.Server.return_value = mock_server

        from cli_agent_orchestrator.clients.tmux import TmuxClient

        client = TmuxClient(pane_mode=True)
        client.server = mock_server
        yield client


@pytest.fixture
def window_mode_tmux():
    """A client in the default mode, which must ask tmux nothing to address a terminal."""
    with patch("cli_agent_orchestrator.clients.tmux.libtmux") as mock_libtmux:
        mock_server = MagicMock()
        mock_libtmux.Server.return_value = mock_server

        from cli_agent_orchestrator.clients.tmux import TmuxClient

        client = TmuxClient()
        client.server = mock_server
        yield client


def marked_pane(mark, pane_id="%7", inherited=None):
    """A pane, the mark it carries, and a mark its window would lend it.

    Models ``show-options``: without ``-A`` tmux lists only what this pane sets
    itself, and with ``-A`` it adds what the pane would inherit. A double that
    ignores the flag cannot see an implementation that asks for inheritance.

    ``show_option`` is refused outright, because libtmux raises there for an
    unmarked pane and converts the value for a marked one — the two behaviours
    that let the first version of this through.
    """
    pane = MagicMock()
    pane.pane_id = pane_id

    def cmd(*args):
        result = MagicMock()
        if mark is not None:
            result.stdout = [f"{TERMINAL_MARK_OPTION} {mark}"]
        elif "-A" in args and inherited is not None:
            result.stdout = [f"{TERMINAL_MARK_OPTION} {inherited}"]
        else:
            result.stdout = []
        return result

    pane.cmd.side_effect = cmd
    pane.show_option.side_effect = AssertionError(
        "show_option raises for an unmarked pane and converts the value it returns"
    )
    return pane


def session_with(panes=(), window=None):
    session = MagicMock()
    session.windows.get.return_value = window
    session.panes = list(panes)
    return session


# ── resolution ───────────────────────────────────────────────────────


class TestResolvePane:
    def test_a_window_of_that_name_still_wins(self, tmux):
        """Window mode is untouched: the mark is never consulted."""
        window = MagicMock()
        session = session_with(panes=[marked_pane("other")], window=window)
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", "win") is window.active_pane

    def test_falls_back_to_the_marked_pane(self, tmux):
        wanted = marked_pane("coder-3", "%4")
        session = session_with(panes=[marked_pane("reviewer-7", "%3"), wanted])
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", "coder-3") is wanted

    def test_a_sibling_mark_is_not_accepted(self, tmux):
        """The failure this whole change exists to prevent."""
        session = session_with(panes=[marked_pane("reviewer-7", "%3")])
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", "coder-3") is None

    def test_an_unmarked_pane_does_not_break_the_scan(self, tmux):
        """The reported blocker: an ordinary host window's shell pane has no mark.

        Asking such a pane for the option by name raises, so a per-pane read
        aborted `create_pane` before the first split.
        """
        session = session_with(panes=[marked_pane(None, "%0"), marked_pane("coder-3", "%4")])
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", "coder-3").pane_id == "%4"
        assert tmux._resolve_pane(session, "ses", "nobody") is None

    def test_a_mark_on_the_window_does_not_answer_for_its_panes(self, tmux):
        """A pane option falls back to its window, so an inherited mark would match all."""
        session = session_with(panes=[marked_pane(None, "%0", inherited="coder-3")])
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", "coder-3") is None

    def test_a_lookup_that_fails_for_another_reason_stays_visible(self, tmux):
        """Only "this pane has no such option" means no match. Anything else is real."""
        pane = marked_pane("coder-3", "%4")
        pane.cmd.side_effect = LibTmuxException("server gone")
        session = session_with(panes=[pane])
        tmux.server.sessions.get.return_value = session

        with pytest.raises(LibTmuxException):
            tmux._resolve_pane(session, "ses", "coder-3")

    @pytest.mark.parametrize("name", ["123", "on", "off"])
    def test_a_name_libtmux_would_convert_still_resolves(self, tmux, name):
        """`validate_tmux_name` accepts these, and libtmux turns them into int/bool."""
        wanted = marked_pane(name, "%4")
        session = session_with(panes=[marked_pane(None, "%0"), wanted])
        tmux.server.sessions.get.return_value = session

        assert tmux._resolve_pane(session, "ses", name) is wanted

    def test_required_raises_when_neither_exists(self, tmux):
        session = session_with()
        tmux.server.sessions.get.return_value = session

        with pytest.raises(ValueError, match="Window 'coder-3' not found"):
            tmux._resolve_pane(session, "ses", "coder-3", required=True)


class TestSendTargetAddressesThePane:
    def test_marked_terminal_is_addressed_by_pane_id(self, tmux):
        session = session_with(panes=[marked_pane("coder-3", "%4")])
        tmux.server.sessions.get.return_value = session

        assert tmux._send_target("ses", "coder-3") == "%4"

    def test_window_terminal_keeps_the_window_target(self, tmux):
        session = session_with(window=MagicMock())
        tmux.server.sessions.get.return_value = session

        assert tmux._send_target("ses", "win") == "ses:win"

    def test_window_mode_asks_tmux_nothing(self, window_mode_tmux):
        """The send path built this string with zero tmux calls before panes existed."""
        assert window_mode_tmux._send_target("ses", "win") == "ses:win"
        window_mode_tmux.server.sessions.get.assert_not_called()

    def test_an_unreadable_listing_still_delivers(self, tmux):
        """A listing that will not read must not abort the send."""
        tmux.server.sessions.get.side_effect = LibTmuxException("server gone")

        assert tmux._send_target("ses", "coder-3") == "ses:coder-3"

    @pytest.mark.parametrize(
        "sibling, shown, expected",
        [("coder-2", "%4", True), ("coder-2", "%5", False), (None, "%4", True)],
        ids=["own-pane", "sibling-pane", "sibling-closes"],
    )
    def test_input_in_a_sibling_pane_is_not_input_to_this_terminal(
        self, tmux, caplog, sibling, shown, expected
    ):
        """A client shows the active pane of its window, and CAO uses the marked one.

        A sibling that closes during the lookup has no mark any more, which is no error.
        """
        tmux.server.sessions.get.return_value = session_with(
            panes=[marked_pane(sibling, "%5"), marked_pane("coder-3", "%4")]
        )
        tmux.server.cmd.return_value = MagicMock(
            returncode=0, stdout=[f"{int(time.time())} {shown}"], stderr=[]
        )

        assert tmux.has_recent_client_input("ses", "coder-3", 60) is expected
        own_screen = f"{TERMINAL_MARK_OPTION} coder-3"  # what the double prints for any command
        assert tmux.get_history("ses", "coder-3", input_pane=True) == own_screen
        assert not caplog.records

    def test_a_mark_that_cannot_be_read_is_an_error(self, tmux):
        """``show-options`` then prints nothing, as it does for a pane without a mark."""
        tmux.server.sessions.get.return_value = session_with(panes=[marked_pane(None, "%4")])
        tmux.server.cmd.return_value = MagicMock(
            returncode=0, stdout=[f"{int(time.time())} %4"], stderr=[]
        )

        with pytest.raises(ValueError, match="No pane found for ses:coder-3"):
            tmux.has_recent_client_input("ses", "coder-3", 60)


# ── creation ─────────────────────────────────────────────────────────


class TestCreatePane:
    def _session(self, tmux, existing_marks=()):
        host_window = MagicMock()
        session = session_with(panes=[marked_pane(m) for m in existing_marks], window=host_window)
        tmux.server.sessions.get.return_value = session
        return session, host_window

    def test_marks_the_new_pane_with_the_terminal_name(self, tmux, tmp_path):
        from cli_agent_orchestrator.clients.tmux import TERMINAL_ID_OPTION, TERMINAL_MARK_OPTION

        _, host_window = self._session(tmux)
        new_pane = host_window.split.return_value

        result = tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        assert result == "coder-3"
        # The name mark addresses the pane for lookups; the id mark is what
        # exact-identity teardown matches on, and both are stamped at creation.
        assert new_pane.set_option.call_args_list == [
            call(TERMINAL_MARK_OPTION, "coder-3"),
            call(TERMINAL_ID_OPTION, "tid"),
        ]

    def test_raises_the_shared_servers_history_limit(self, tmux, tmp_path):
        """A session that predates this fix must still get the scrollback floor
        raised before the split pane exists (#728)."""
        from cli_agent_orchestrator.constants import TMUX_HISTORY_LIMIT

        self._session(tmux)

        def cmd(*args):
            if "show-options" in args:
                return MagicMock(returncode=0, stdout=["history-limit 2000"], stderr=[])
            return MagicMock(returncode=0, stdout=[], stderr=[])

        tmux.server.cmd.side_effect = cmd

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        tmux.server.cmd.assert_any_call(
            "start-server", ";", "set-option", "-g", "history-limit", str(TMUX_HISTORY_LIMIT)
        )

    def test_rebalances_the_window(self, tmux, tmp_path):
        _, host_window = self._session(tmux)

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        host_window.select_layout.assert_called_once_with("tiled")

    @pytest.mark.parametrize("layout", ["even-vertical", "even-horizontal"])
    def test_applies_the_requested_layout(self, tmux, tmp_path, layout):
        _, host_window = self._session(tmux)

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path), pane_layout=layout)

        host_window.select_layout.assert_called_once_with(layout)

    def test_none_leaves_the_arrangement_alone(self, tmux, tmp_path):
        """The one layout chosen by someone who arranges the window themselves."""
        _, host_window = self._session(tmux)

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path), pane_layout="none")

        host_window.select_layout.assert_not_called()

    @pytest.mark.parametrize(
        ("layout", "direction"),
        [
            ("tiled", PaneDirection.Below),
            ("even-vertical", PaneDirection.Below),
            ("even-horizontal", PaneDirection.Right),
            ("none", PaneDirection.Below),
        ],
    )
    def test_the_split_follows_the_layout_axis(self, tmux, tmp_path, layout, direction):
        """tmux refuses a split for want of room along the axis being split, not
        the one the layout settles on -- so a mismatch caps the window early."""
        _, host_window = self._session(tmux)

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path), pane_layout=layout)

        assert host_window.split.call_args.kwargs["direction"] is direction

    def test_an_unknown_layout_says_which_names_exist(self, tmux, tmp_path):
        """The factory validates config; a direct caller gets a message, not a KeyError."""
        self._session(tmux)

        with pytest.raises(ValueError, match="even-vertical"):
            tmux.create_pane(
                "ses", "cao-agents", "coder-3", "tid", str(tmp_path), pane_layout="grid"
            )

    def test_an_unknown_layout_is_refused_before_the_host_window_exists(self, tmux, tmp_path):
        """The first terminal opens the host window instead of splitting it. Validating at
        the split would accept a bad layout for that one spawn and refuse the next."""
        session = session_with(panes=[], window=None)
        tmux.server.sessions.get.return_value = session

        with pytest.raises(ValueError, match="even-vertical"):
            tmux.create_pane(
                "ses", "cao-agents", "coder-3", "tid", str(tmp_path), pane_layout="grid"
            )
        session.new_window.assert_not_called()

    def test_carries_the_terminal_id_into_the_pane_environment(self, tmux, tmp_path):
        _, host_window = self._session(tmux)

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid-42", str(tmp_path))

        assert host_window.split.call_args.kwargs["environment"]["CAO_TERMINAL_ID"] == "tid-42"

    def test_split_pane_sets_histfile_to_dev_null_over_forwarded(self, tmux, tmp_path):
        """The pane shell must not write agent launch commands to the user's history."""
        _, host_window = self._session(tmux)

        tmux.create_pane(
            "ses",
            "cao-agents",
            "coder-3",
            "tid-42",
            str(tmp_path),
            extra_env={"HISTFILE": "/tmp/operator_hist"},
        )

        assert host_window.split.call_args.kwargs["environment"]["HISTFILE"] == "/dev/null"

    def test_first_pane_of_a_new_host_window_sets_histfile_to_dev_null(self, tmux, tmp_path):
        session = session_with()
        tmux.server.sessions.get.return_value = session

        tmux.create_pane(
            "ses",
            "cao-agents",
            "coder-3",
            "tid-42",
            str(tmp_path),
            extra_env={"HISTFILE": "/tmp/operator_hist"},
        )

        assert session.new_window.call_args.kwargs["environment"]["HISTFILE"] == "/dev/null"

    def test_refuses_a_name_already_marked(self, tmux, tmp_path):
        """Two panes with one mark would make every later lookup ambiguous."""
        _, host_window = self._session(tmux, existing_marks=["coder-3"])

        with pytest.raises(ValueError, match="already exists"):
            tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))
        host_window.split.assert_not_called()

    def test_an_absent_host_window_is_created(self, tmux, tmp_path):
        """Nothing in CAO makes this window, so the first pane terminal must."""
        from cli_agent_orchestrator.clients.tmux import TERMINAL_ID_OPTION, TERMINAL_MARK_OPTION

        session = session_with()
        tmux.server.sessions.get.return_value = session
        new_pane = session.new_window.return_value.panes[0]

        assert tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path)) == "coder-3"
        assert session.new_window.call_args.kwargs["window_name"] == "cao-agents"
        assert new_pane.set_option.call_args_list == [
            call(TERMINAL_MARK_OPTION, "coder-3"),
            call(TERMINAL_ID_OPTION, "tid"),
        ]

    def test_a_full_host_window_asks_for_a_window_instead(self, tmux, tmp_path):
        """tmux refuses a split for want of space with a plain LibTmuxException."""
        from cli_agent_orchestrator.clients.tmux import PaneSpawnUnavailable

        _, host_window = self._session(tmux)
        host_window.split.side_effect = LibTmuxException("no space for new pane")

        with pytest.raises(PaneSpawnUnavailable):
            tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))


# ── teardown and attach ──────────────────────────────────────────────


class TestKillReachesThePane:
    def test_kills_the_marked_pane_not_the_window(self, tmux):
        pane = marked_pane("coder-3", "%4")
        tmux.server.sessions.get.return_value = session_with(panes=[pane])

        assert tmux.kill_window("cao-ses", "coder-3") is True
        pane.kill.assert_called_once()

    def test_unknown_terminal_is_not_a_kill(self, tmux):
        pane = marked_pane("reviewer-7", "%3")
        tmux.server.sessions.get.return_value = session_with(panes=[pane])

        assert tmux.kill_window("cao-ses", "coder-3") is False
        pane.kill.assert_not_called()


class TestWebViewAttachCommand:
    def test_links_the_panes_window_without_selecting_a_pane(self, tmux):
        """The WebSocket handler selects the pane (one active pane per window,
        not per client), so the chain carries no pane target that could fail
        after the view exists."""
        pane = marked_pane("coder-3", "%4")
        pane.window.window_id = "@2"
        tmux.server.sessions.get.return_value = session_with(panes=[pane])

        argv = tmux.web_view_attach_command("ses", "coder-3")

        assert argv[argv.index("link-window") + 2] == "@2"
        assert "select-pane" not in argv and "%4" not in argv

    def test_window_terminal_links_its_window(self, tmux):
        tmux.server.sessions.get.return_value = session_with(window=MagicMock())

        argv = tmux.web_view_attach_command("ses", "win")

        assert argv[argv.index("link-window") + 2] == "ses:win"
        assert "select-pane" not in argv


class TestWebViewAttachPlan:
    def test_a_pane_terminal_links_the_window_it_names_for_focus(self, tmux):
        """Argv and focus come from one lookup, so they cannot disagree."""
        pane = marked_pane("coder-3", "%4")
        pane.window.window_id = "@2"
        tmux.server.sessions.get.return_value = session_with(panes=[pane])

        argv, focus = tmux.web_view_attach_plan("ses", "coder-3")

        assert focus == ("@2", "%4")
        assert argv[argv.index("link-window") + 2] == "@2"
        assert tmux.server.sessions.get.call_count == 1

    def test_a_window_terminal_needs_no_focus(self, tmux):
        tmux.server.sessions.get.return_value = session_with(window=MagicMock())

        argv, focus = tmux.web_view_attach_plan("ses", "win")

        assert focus is None
        assert argv[argv.index("link-window") + 2] == "ses:win"

    def test_an_unreadable_listing_raises_instead_of_needing_no_focus(self, tmux):
        from cli_agent_orchestrator.clients.tmux import TmuxLookupError

        tmux.server.sessions.get.side_effect = ValueError("not enough values to unpack")

        with pytest.raises(TmuxLookupError):
            tmux.web_view_attach_plan("ses", "coder-3")

    def test_the_plain_command_still_degrades_to_the_window_target(self, tmux):
        tmux.server.sessions.get.side_effect = ValueError("not enough values to unpack")

        argv = tmux.web_view_attach_command("ses", "coder-3")

        assert argv[argv.index("link-window") + 2] == "ses:coder-3"

    def test_select_pane_targets_the_pane(self, tmux):
        tmux.server.cmd.return_value = MagicMock(returncode=0, stderr=[])

        tmux.select_pane("%4")

        tmux.server.cmd.assert_called_once_with("select-pane", "-t", "%4")

    @pytest.mark.parametrize("bad", ["4", "%4; kill-server", "ses:win", "", "%"])
    def test_select_pane_refuses_anything_but_a_pane_id(self, tmux, bad):
        with pytest.raises(ValueError):
            tmux.select_pane(bad)
        tmux.server.cmd.assert_not_called()

    def test_select_pane_failure_raises(self, tmux):
        from cli_agent_orchestrator.clients.tmux import TmuxLookupError

        tmux.server.cmd.return_value = MagicMock(returncode=1, stderr=["can't find pane: %4"])

        with pytest.raises(TmuxLookupError):
            tmux.select_pane("%4")


class TestWebViewArgv:
    def test_view_is_private_and_tagged_with_its_owner(self):
        from cli_agent_orchestrator.clients.tmux import web_view_attach_argv

        argv = web_view_attach_argv("cao-s", "cao-s:w", view_name="caoweb-x")

        assert argv[argv.index("attach-session") + 2] == "caoweb-x"
        assert argv[argv.index("@cao_web_view_of") + 1] == "cao-s"
        # The placeholder window is gone before anything attaches.
        assert argv.index("kill-window") < argv.index("attach-session")
        # destroy-unattached only after attaching: set earlier it kills the view.
        assert argv.index("destroy-unattached") > argv.index("attach-session")

    @pytest.mark.parametrize(
        "option,value",
        [
            # create_session sets mouse on agent sessions (#546); a view starts
            # from tmux's global default (off), and xterm.js then turns wheel
            # ticks into Up/Down keys sent to the agent.
            ("mouse", "on"),
            # The client exits when the view is destroyed, whatever tmux.conf says.
            ("detach-on-destroy", "on"),
            # Locked to its pane (issue #1112): no prefix, and a key table that
            # binds nothing but the wheel, so a key cannot reach another pane
            # or run a tmux command from the browser.
            ("key-table", "caoweb-locked"),
            ("prefix", "None"),
            ("prefix2", "None"),
        ],
    )
    def test_view_sets_session_options_before_attaching(self, option, value):
        from cli_agent_orchestrator.clients.tmux import web_view_attach_argv

        argv = web_view_attach_argv("cao-s", "cao-s:w", view_name="caoweb-x")

        at = argv.index(option)
        assert argv[at - 3 : at + 2] == ["set-option", "-t", "caoweb-x", option, value]
        assert at < argv.index("attach-session")

    def test_view_binds_the_wheel_into_its_key_table_before_selecting_it(self):
        from cli_agent_orchestrator.clients.tmux import WEB_VIEW_KEY_TABLE, web_view_attach_argv

        argv = web_view_attach_argv("cao-s", "cao-s:w", view_name="caoweb-x")

        table_at = argv.index(WEB_VIEW_KEY_TABLE)
        assert argv[table_at - 2 : table_at + 2] == [
            "bind-key",
            "-T",
            WEB_VIEW_KEY_TABLE,
            "WheelUpPane",
        ]
        # One command argument: tmux parses the braced blocks out of it.
        command = argv[table_at + 2]
        assert "send-keys -M" in command and "copy-mode -e" in command
        assert table_at < argv.index("key-table") < argv.index("attach-session")
        # Only the wheel: no click, drag, double-click or menu key is bound.
        assert argv.count(WEB_VIEW_KEY_TABLE) == 2  # the binder's -T and the option's value

    def test_web_view_owner_maps_only_views(self):
        from cli_agent_orchestrator.clients.tmux import web_view_owner

        owners = {"caoweb-x": "cao-s"}
        assert web_view_owner("caoweb-x", owners.get) == "cao-s"
        assert web_view_owner("caoweb-gone", owners.get) is None
        assert web_view_owner("cao-s", owners.get) == "cao-s"
        assert web_view_owner(None, owners.get) is None

    def test_view_names_never_look_like_cao_sessions(self):
        from cli_agent_orchestrator.clients.tmux import web_view_attach_argv
        from cli_agent_orchestrator.constants import SESSION_PREFIX

        argv = web_view_attach_argv("cao-s", "cao-s:w")
        view = argv[argv.index("attach-session") + 2]
        assert view.startswith("caoweb-") and not view.startswith(SESSION_PREFIX)
        assert web_view_attach_argv("cao-s", "cao-s:w") != argv  # fresh name each time


class TestWebViewCleanup:
    def test_kill_session_kills_its_views_first_and_only_its_own(self, tmux):
        listing = MagicMock(
            returncode=0,
            stdout=[
                "caoweb-a|cao-s",
                "caoweb-b|cao-other",
                "caoweb-c|",
                "personal|cao-s",
            ],
        )
        tmux.server.cmd.return_value = listing
        tmux.server.sessions.get.return_value = None  # session itself already gone

        tmux.kill_session("cao-s")

        kills = [c.args for c in tmux.server.cmd.call_args_list if c.args[0] == "kill-session"]
        assert kills == [("kill-session", "-t", "=caoweb-a")]

    def test_view_listing_failure_does_not_block_teardown(self, tmux):
        tmux.server.cmd.side_effect = RuntimeError("socket gone")
        tmux.server.sessions.get.return_value = None

        assert tmux.kill_session("cao-s") is False  # absent, not an exception

    def test_unhinted_identity_scan_skips_views(self, tmux):
        real, view = MagicMock(), MagicMock()
        real.name, view.name = "cao-s", "caoweb-1"
        tmux.server.sessions = [real, view]

        assert tmux._sessions_for_identity_scan(None) == [real]


# ── captions ─────────────────────────────────────────────────────────


def host_window(own_border=None):
    """A pane window, and the border setting it carries itself.

    Models ``show-options -w``: without ``-A`` tmux lists only what this window
    sets, so a double that answers for the inherited default cannot see an
    implementation that asks the window what it set. ``show_option`` is not
    modelled, because the implementation must not use it.
    """
    window = MagicMock()
    lines = [] if own_border is None else [f"pane-border-status {own_border}"]
    window.cmd.return_value.stdout = lines
    return window


class TestPaneCaptions:
    """A shared window is only readable if a person can tell the panes apart.

    The caption reads the mark, not ``pane_title``: measured on tmux 3.6a, a
    program in the pane sets its own title with OSC 2, so the title becomes
    whatever the agent's TUI wants while the mark survives.
    """

    def test_the_caption_format_is_the_one_verified_against_tmux(self):
        """Pinned to the exact string rendered on tmux 3.6a, not to its shape.

        A malformed conditional still contains the mark, so a substring check
        passes on a format tmux would refuse. Renaming the mark fails this on
        purpose: the renamed format has not been put in front of tmux.
        """
        from cli_agent_orchestrator.clients.tmux import BORDER_CAPTION_FORMAT

        assert BORDER_CAPTION_FORMAT == " #{?@cao_terminal,#{@cao_terminal},#{pane_index}} "

    def test_the_caption_never_reads_the_pane_title(self):
        from cli_agent_orchestrator.clients.tmux import BORDER_CAPTION_FORMAT

        assert "pane_title" not in BORDER_CAPTION_FORMAT

    def test_a_created_host_window_is_captioned(self, tmux, tmp_path):
        from cli_agent_orchestrator.clients.tmux import (
            BORDER_CAPTION_FORMAT,
            BORDER_FORMAT_OPTION,
            BORDER_STATUS_OPTION,
            BORDER_STATUS_TOP,
        )

        session = session_with()
        window = host_window()
        session.new_window.return_value = window
        tmux.server.sessions.get.return_value = session

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        assert window.set_option.call_args_list == [
            call(BORDER_STATUS_OPTION, BORDER_STATUS_TOP),
            call(BORDER_FORMAT_OPTION, BORDER_CAPTION_FORMAT),
        ]

    def test_a_window_opened_before_captions_existed_gets_them(self, tmux, tmp_path):
        """The window outlives cao-server, so creation time is not the only chance."""
        from cli_agent_orchestrator.clients.tmux import BORDER_STATUS_OPTION

        window = host_window()
        session = session_with(window=window)
        tmux.server.sessions.get.return_value = session

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        assert BORDER_STATUS_OPTION in str(window.set_option.call_args_list)

    @pytest.mark.parametrize("own_border", ["off", "top", "bottom"])
    def test_a_window_with_its_own_border_setting_is_left_alone(self, tmux, tmp_path, own_border):
        """Somebody who set this deliberately keeps it — including ``off``."""
        window = host_window(own_border=own_border)
        session = session_with(window=window)
        tmux.server.sessions.get.return_value = session

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        window.set_option.assert_not_called()

    def test_the_setting_never_leaves_that_window(self, tmux, tmp_path):
        """Window scope only, so the user's own windows keep their borders."""
        session = session_with()
        session.new_window.return_value = host_window()
        tmux.server.sessions.get.return_value = session

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        for mock in (session.set_option, tmux.server.set_option):
            assert not [c for c in mock.call_args_list if "pane-border" in str(c)]

    def test_a_tmux_that_refuses_the_options_still_gives_the_terminal(self, tmux, tmp_path):
        """The captions are cosmetic; losing them must not lose the spawn."""
        session = session_with()
        window = host_window()
        window.set_option.side_effect = LibTmuxException("unknown option: pane-border-status")
        session.new_window.return_value = window
        tmux.server.sessions.get.return_value = session

        assert tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path)) == "coder-3"

    def test_a_tmux_that_refuses_the_read_still_gives_the_terminal(self, tmux, tmp_path):
        """Asking the window what it set is the first thing that can fail."""
        window = host_window()
        window.cmd.side_effect = LibTmuxException("no server running")
        session = session_with(window=window)
        tmux.server.sessions.get.return_value = session

        assert tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path)) == "coder-3"

    def test_the_caption_comes_after_the_split(self, tmux, tmp_path):
        """A caption costs a row per pane, so it must not decide whether this fits."""
        window = host_window()
        session = session_with(window=window)
        tmux.server.sessions.get.return_value = session

        tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        names = [c[0] for c in window.mock_calls]
        assert names.index("split") < names.index("set_option")

    def test_a_full_window_is_still_captioned(self, tmux, tmp_path):
        """The placement is settled once the split has been tried, so caption anyway.

        Otherwise a window already at capacity when it was opened by an earlier
        version would never be captioned: every spawn into it raises first.
        """
        from cli_agent_orchestrator.clients.tmux import (
            BORDER_STATUS_OPTION,
            PaneSpawnUnavailable,
        )

        window = host_window()
        window.split.side_effect = LibTmuxException("no space for new pane")
        session = session_with(window=window)
        tmux.server.sessions.get.return_value = session

        with pytest.raises(PaneSpawnUnavailable):
            tmux.create_pane("ses", "cao-agents", "coder-3", "tid", str(tmp_path))

        assert BORDER_STATUS_OPTION in str(window.set_option.call_args_list)


class TestEscapeTime:
    def test_reads_the_server_option(self, tmux):
        tmux.server.cmd.return_value = MagicMock(returncode=0, stdout=["500"], stderr=[])

        assert tmux.escape_time_ms() == 500
        tmux.server.cmd.assert_called_once_with("show-options", "-sv", "escape-time")

    @pytest.mark.parametrize(
        "result",
        [
            MagicMock(returncode=1, stdout=[], stderr=["no server running"]),
            MagicMock(returncode=0, stdout=[], stderr=[]),
            MagicMock(returncode=0, stdout=["ten"], stderr=[]),
        ],
        ids=["failed", "empty", "not-a-number"],
    )
    def test_an_unreadable_answer_is_none(self, tmux, result):
        tmux.server.cmd.return_value = result

        assert tmux.escape_time_ms() is None

    def test_a_server_error_is_none(self, tmux):
        tmux.server.cmd.side_effect = LibTmuxException("no server running")

        assert tmux.escape_time_ms() is None
