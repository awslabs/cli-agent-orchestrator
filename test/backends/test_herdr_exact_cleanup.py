"""Exact-identity teardown for herdr: the snapshot's terminal_id decides.

Herdr offers no atomic compare-and-close, so the contract is deliberately
conservative: any snapshot that cannot be trusted, any terminal id that resolves
to more than one pane, and any close the next fresh snapshot cannot confirm all
answer UNKNOWN or STILL_PRESENT rather than success. These tests pin that, and
that the workspace/tab LABEL is never used as a fallback -- labels are reusable
and a tombstone shares them with its replacement.
"""

import json
from unittest.mock import MagicMock, call, patch

import pytest

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend


@pytest.fixture
def backend():
    # __new__ skips __init__ (which probes for the herdr binary); only the
    # snapshot path and JSON parsing are under test here.
    return HerdrBackend.__new__(HerdrBackend)


def _completed(stdout="", returncode=0):
    mock = MagicMock()
    mock.stdout = stdout
    mock.returncode = returncode
    mock.stderr = ""
    return mock


def _snapshot(*panes, tabs=(), workspaces=()):
    return _completed(
        json.dumps(
            {
                "id": "cli:api:snapshot",
                "result": {
                    "snapshot": {
                        "panes": list(panes),
                        "tabs": list(tabs),
                        "workspaces": list(workspaces),
                    }
                },
            }
        )
    )


TARGET = {"pane_id": "w1:p1", "terminal_id": "tid-1", "tab_id": "w1:t1", "workspace_id": "w1"}


class TestAbsence:
    def test_absent_when_a_fresh_snapshot_has_no_such_terminal_id(self, backend):
        other = {"pane_id": "w1:p2", "terminal_id": "tid-other"}
        backend.remember_native_terminal_id("tid-1", "tid-1")
        with patch.object(backend, "_run_herdr", return_value=_snapshot(other)) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.ABSENT
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_absent_when_the_snapshot_has_no_panes_at_all(self, backend):
        backend.remember_native_terminal_id("tid-1", "tid-1")
        with patch.object(backend, "_run_herdr", return_value=_snapshot()):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.ABSENT

    def test_the_label_is_never_used_as_a_fallback(self, backend):
        """A replacement holds the old labels; the snapshot decides, not the name."""
        replacement = {
            "pane_id": "w1:p2",
            "terminal_id": "tid-new",
            "tab_id": "w1:t1",
            "workspace_id": "w1",
        }
        backend.remember_native_terminal_id("tid-old", "tid-old")
        with patch.object(backend, "_run_herdr", return_value=_snapshot(replacement)) as run:
            result = backend.cleanup_terminal_exact("tid-old", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.ABSENT
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]


class TestUnknown:
    def test_a_failed_snapshot_is_unknown(self, backend):
        with patch.object(backend, "_run_herdr", return_value=_completed("", returncode=1)):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN

    def test_a_raising_snapshot_is_unknown(self, backend):
        with patch.object(backend, "_run_herdr", side_effect=OSError("herdr CLI not found")):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN

    @pytest.mark.parametrize(
        "payload",
        [
            "not json at all",
            json.dumps({"result": "weird"}),
            json.dumps({"result": {"snapshot": {"panes": "nope"}}}),
            json.dumps({"result": {"snapshot": {"panes": ["not-a-dict"]}}}),
            json.dumps({"result": {"snapshot": "not-a-dict"}}),
        ],
    )
    def test_a_malformed_snapshot_is_unknown(self, backend, payload):
        with patch.object(backend, "_run_herdr", return_value=_completed(payload)) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_duplicate_terminal_ids_are_unknown_and_close_nothing(self, backend):
        panes = [
            {"pane_id": "w1:p1", "terminal_id": "tid-1"},
            {"pane_id": "w1:p2", "terminal_id": "tid-1"},
        ]
        with patch.object(backend, "_run_herdr", return_value=_snapshot(*panes)) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_a_match_with_no_usable_pane_id_is_unknown(self, backend):
        with patch.object(
            backend, "_run_herdr", return_value=_snapshot({"terminal_id": "tid-1"})
        ) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_a_non_string_terminal_id_is_unknown(self, backend):
        """An id this code cannot even compare must not read as absence."""
        with patch.object(
            backend, "_run_herdr", return_value=_snapshot({"pane_id": "w1:p1", "terminal_id": 7})
        ) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_a_pane_without_a_terminal_id_is_not_an_error(self, backend):
        """Foreign panes are ordinary; their presence does not block absence."""
        panes = [{"pane_id": "w1:p1"}, {"pane_id": "w1:p2", "terminal_id": "tid-other"}]
        backend.remember_native_terminal_id("tid-1", "tid-1")
        with patch.object(backend, "_run_herdr", return_value=_snapshot(*panes)):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.ABSENT

    def test_an_unconfirmable_post_close_snapshot_is_unknown(self, backend):
        responses = [_snapshot(TARGET), _completed(), _completed("", returncode=1)]
        with patch.object(backend, "_run_herdr", side_effect=responses):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN


class TestClose:
    def test_a_confirmed_close_is_deleted(self, backend):
        responses = [_snapshot(TARGET), _completed(), _snapshot({"pane_id": "w1:p2"})]
        with patch.object(backend, "_run_herdr", side_effect=responses) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.DELETED
        assert run.call_args_list[1] == call(["pane", "close", "w1:p1"], check=False)

    def test_a_close_the_next_snapshot_contradicts_is_still_present(self, backend):
        responses = [_snapshot(TARGET), _completed(), _snapshot(TARGET)]
        with patch.object(backend, "_run_herdr", side_effect=responses) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT
        assert run.call_args_list[1] == call(["pane", "close", "w1:p1"], check=False)

    def test_a_failing_close_that_leaves_the_pane_is_still_present(self, backend):
        responses = [_snapshot(TARGET), _completed("", returncode=1), _snapshot(TARGET)]
        with patch.object(backend, "_run_herdr", side_effect=responses):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT

    def test_a_failing_close_that_really_removed_it_is_deleted(self, backend):
        responses = [_snapshot(TARGET), _completed("", returncode=1), _snapshot()]
        with patch.object(backend, "_run_herdr", side_effect=responses):
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.DELETED

    def test_proof_only_reports_still_present_without_closing(self, backend):
        with patch.object(backend, "_run_herdr", return_value=_snapshot(TARGET)) as run:
            result = backend.cleanup_terminal_exact("tid-1", "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_no_terminal_id_is_unknown(self, backend):
        with patch.object(backend, "_run_herdr", return_value=_snapshot(TARGET)) as run:
            result = backend.cleanup_terminal_exact("")

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert run.call_args_list == []


CAO_ID = "abcd1234"
HERDR_ID = "term_66175f330cb691"
HERDR_PANE = {
    "pane_id": "w1:p1",
    "terminal_id": HERDR_ID,
    "tab_id": "w1:t1",
    "workspace_id": "w1",
}


def _create_result(pane_id="w1:p1", terminal_id=HERDR_ID, workspace_id="w1", tab_id="w1:t1"):
    return _completed(
        json.dumps(
            {
                "id": "cli:workspace:create",
                "result": {
                    "root_pane": {
                        "pane_id": pane_id,
                        "terminal_id": terminal_id,
                        "workspace_id": workspace_id,
                        "tab_id": tab_id,
                    }
                },
            }
        )
    )


class TestCaoIdentityOnHerdrIds:
    """herdr fills snapshot terminal_id with its own id, not CAO's (#1565)."""

    def test_a_live_pane_is_unknown_when_no_herdr_id_was_recorded(self, backend):
        """Without a recorded herdr id, a live pane is not proof of absence."""
        with patch.object(backend, "_run_herdr", return_value=_snapshot(HERDR_PANE)) as run:
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.UNKNOWN
        assert "no recorded herdr id" in result.detail
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_remembered_herdr_id_proves_a_live_cao_terminal(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        with patch.object(backend, "_run_herdr", return_value=_snapshot(HERDR_PANE)) as run:
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT
        assert "w1:p1" in result.detail
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_workspace_create_records_the_herdr_id_for_later_proof(self, backend):
        responses = [_create_result(), _completed(), _snapshot(HERDR_PANE)]
        with patch.object(backend, "_run_herdr", side_effect=responses) as run:
            backend._workspace_cache = {}
            backend._pane_cache = {}
            backend.create_session("sess-a", "win-1", CAO_ID, "/tmp")
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT
        assert run.call_args_list[-1] == call(["api", "snapshot"], check=False)

    def test_tab_create_records_the_herdr_id_for_later_proof(self, backend):
        responses = [
            _completed(
                json.dumps({"result": {"workspaces": [{"label": "sess-a", "workspace_id": "w1"}]}})
            ),
            _create_result(),
            _snapshot(HERDR_PANE),
        ]
        with patch.object(backend, "_run_herdr", side_effect=responses):
            backend._workspace_cache = {}
            backend._pane_cache = {}
            backend.create_window("sess-a", "win-1", CAO_ID, "/tmp")
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.STILL_PRESENT

    def test_close_uses_the_pane_found_by_the_recorded_herdr_id(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        responses = [_snapshot(HERDR_PANE), _completed(), _snapshot()]
        with patch.object(backend, "_run_herdr", side_effect=responses) as run:
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1")

        assert result.outcome is TerminalCleanupOutcome.DELETED
        assert run.call_args_list[1] == call(["pane", "close", "w1:p1"], check=False)

    def test_a_shared_label_is_still_not_a_match(self, backend):
        other = {
            "pane_id": "w1:p2",
            "terminal_id": "term_someone_else",
            "tab_id": "w1:t1",
            "workspace_id": "w1",
        }
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        with patch.object(backend, "_run_herdr", return_value=_snapshot(other)) as run:
            result = backend.cleanup_terminal_exact(CAO_ID, "sess-a", "win-1", close=False)

        assert result.outcome is TerminalCleanupOutcome.ABSENT
        assert run.call_args_list == [call(["api", "snapshot"], check=False)]

    def test_get_pane_id_finds_the_cao_terminal_after_a_snapshot_refresh(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend._pane_cache = {}
        backend._pane_id_map = {}
        backend._pane_id_map_ts = 0.0
        with patch.object(backend, "_run_herdr", return_value=_snapshot(HERDR_PANE)):
            assert backend.get_pane_id(CAO_ID) == "w1:p1"

    def test_remember_ignores_a_blank_cao_or_herdr_id(self, backend):
        backend.remember_native_terminal_id(CAO_ID, "")
        backend.remember_native_terminal_id("", HERDR_ID)
        assert backend.native_terminal_id(CAO_ID) is None
        assert backend.native_terminal_id("") is None

    def test_remembering_a_new_herdr_id_drops_the_previous_pair(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend.remember_native_terminal_id(CAO_ID, "term_other")

        assert backend.native_terminal_id(CAO_ID) == "term_other"
        assert backend._native_id_maps()[1].get(HERDR_ID) is None
        assert backend._native_id_maps()[1]["term_other"] == CAO_ID

    def test_remembering_the_same_pair_twice_keeps_both_directions(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)

        assert backend.native_terminal_id(CAO_ID) == HERDR_ID
        assert backend._native_id_maps()[1] == {HERDR_ID: CAO_ID}

    def test_remembering_an_herdr_id_taken_by_another_cao_id_drops_the_other(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend.remember_native_terminal_id("other-cao", HERDR_ID)

        assert backend.native_terminal_id(CAO_ID) is None
        assert backend.native_terminal_id("other-cao") == HERDR_ID

    def test_forget_drops_both_directions(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend.forget_native_terminal_id(CAO_ID)

        assert backend.native_terminal_id(CAO_ID) is None
        assert HERDR_ID not in backend._native_id_maps()[1]

    def test_forget_ignores_a_blank_terminal_id(self, backend):
        backend.remember_native_terminal_id(CAO_ID, HERDR_ID)
        backend.forget_native_terminal_id("")

        assert backend.native_terminal_id(CAO_ID) == HERDR_ID
        assert backend._native_id_maps()[1] == {HERDR_ID: CAO_ID}

    def test_create_does_not_record_a_non_string_herdr_id(self, backend):
        responses = [_create_result(terminal_id=42), _completed()]
        with patch.object(backend, "_run_herdr", side_effect=responses):
            backend._workspace_cache = {}
            backend._pane_cache = {}
            backend.create_session("sess-a", "win-1", CAO_ID, "/tmp")

        assert backend.native_terminal_id(CAO_ID) is None
