"""Tests for ``cao workflow upgrade`` as a thin HTTP client.

The verb previews over ``GET /workflows/{name}/upgrade``, prints the diff, asks before
writing, then confirms over ``POST /workflows/{name}/upgrade`` with the preview's hash.
``--all`` picks its targets out of ``GET /workflows``. ``api_http`` is mocked — no server,
so what is asserted is the argument-checking, the target selection, the prompt, and the
status mapping, which is all this verb owns.

Mirrors ``test_workflow.py``: the same ``runner`` fixture and the same ``_resp`` stand-in
for a ``requests`` response.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.workflow import workflow


@pytest.fixture
def runner():
    return CliRunner()


def _resp(status_code=200, json_body=None):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_body if json_body is not None else {}
    return r


_FORMAT_1_SOURCE = "name: old\nsteps:\n- id: first\n  prompt: go\n"
_FORMAT_2_SOURCE = "version: 2\nname: old\nsteps:\n- id: first\n  prompt: go\n  next:\n"
_PREVIEW_HASH = "a" * 64


def _preview(
    name="old",
    *,
    needs_upgrade=True,
    from_version=1,
    removed_keys=None,
    has_comments=False,
    content_hash=_PREVIEW_HASH,
):
    """A ``GET /workflows/{name}/upgrade`` body."""
    return {
        "name": name,
        "path": f"/specs/{name}.yaml",
        "from_version": from_version if needs_upgrade else 2,
        "to_version": 2,
        "needs_upgrade": needs_upgrade,
        "source": _FORMAT_1_SOURCE if needs_upgrade else _FORMAT_2_SOURCE,
        "upgraded_source": _FORMAT_2_SOURCE,
        "removed_keys": removed_keys if removed_keys is not None else [],
        "has_comments": has_comments,
        "content_hash": content_hash,
    }


def _written(name="old", content_hash="b" * 64):
    """A ``POST /workflows/{name}/upgrade`` body (the YAML write shape)."""
    return {
        "name": name,
        "path": f"/specs/{name}.yaml",
        "content_hash": content_hash,
        "findings": [],
        "status": "pass",
        "reserved_notes": [],
    }


def _row(name, format_version):
    """A ``GET /workflows`` index row, as the ``--all`` selection reads it."""
    return {
        "name": name,
        "source_path": f"/specs/{name}",
        "mode": "sequential",
        "step_count": 1,
        "description": "",
        "indexed_at": "2026-01-01T00:00:00Z",
        "format_version": format_version,
    }


def _route_get(rows=None, previews=None):
    """Serve ``GET /workflows`` and ``GET /workflows/{name}/upgrade`` off one mock.

    Keyed on the URL rather than on call order, because ``--all`` interleaves the list
    call with one preview per target and an order-keyed ``side_effect`` would pass even
    if the verb previewed the wrong names.
    """
    previews = previews or {}

    def _get(url, *args, **kwargs):
        if url.endswith("/upgrade"):
            name = url.rsplit("/", 2)[-2]
            if name not in previews:
                return _resp(404, {"detail": f"unknown workflow '{name}'"})
            return _resp(200, previews[name])
        return _resp(200, rows if rows is not None else [])

    return _get


def _posted_names(mock_req):
    """The workflow names ``--all`` actually confirmed an upgrade for."""
    return [call.args[0].rsplit("/", 2)[-2] for call in mock_req.post.call_args_list]


# ---------------------------------------------------------------------------
# NAME and --all are exclusive, and one of them is required
# ---------------------------------------------------------------------------
def test_a_name_together_with_all_is_an_error(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(workflow, ["upgrade", "old", "--all"])

    assert result.exit_code != 0
    assert "give a workflow name, or --all, but not both" in result.output
    assert mock_req.get.call_count == 0, "the argument check precedes every request"
    assert mock_req.post.call_count == 0


def test_neither_a_name_nor_all_is_an_error(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(workflow, ["upgrade"])

    assert result.exit_code != 0
    assert "give a workflow name, or --all, but not both" in result.output
    assert mock_req.get.call_count == 0
    assert mock_req.post.call_count == 0


# ---------------------------------------------------------------------------
# One named workflow
# ---------------------------------------------------------------------------
def test_yes_confirms_the_upgrade_with_the_previews_hash(runner):
    """The hash the POST carries comes from the preview, so a file edited in between is
    refused by the server rather than upgraded unseen."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code == 0, result.output
    assert mock_req.post.call_count == 1
    args, kwargs = mock_req.post.call_args
    assert args[0].endswith("/workflows/old/upgrade")
    assert kwargs["json"] == {"expected_hash": _PREVIEW_HASH}
    assert "upgraded 'old'" in result.output


def test_the_preview_prints_the_versions_the_removed_keys_and_the_diff(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(
            previews={"old": _preview(removed_keys=["retry", "step 'first': timeout"])}
        )
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code == 0, result.output
    assert "old: format 1 -> 2" in result.output
    assert "removes keys format 1 ignored: retry, step 'first': timeout" in result.output
    assert "+version: 2" in result.output, "the diff of the two texts, not just a summary"


def test_a_file_with_comments_says_they_cannot_be_kept(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview(has_comments=True)})
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code == 0, result.output
    assert "comments cannot be kept when the file is rewritten" in result.output


def test_answering_no_at_the_prompt_writes_nothing(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        result = runner.invoke(workflow, ["upgrade", "old"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "Write the upgrade of 'old'?" in result.output
    assert mock_req.post.call_count == 0


def test_answering_yes_at_the_prompt_writes(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "old"], input="y\n")

    assert result.exit_code == 0, result.output
    assert mock_req.post.call_count == 1
    assert "upgraded 'old'" in result.output


def test_an_already_current_workflow_says_so_and_writes_nothing(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(
            previews={"current": _preview("current", needs_upgrade=False)}
        )
        result = runner.invoke(workflow, ["upgrade", "current", "--yes"])

    assert result.exit_code == 0, result.output
    assert "current: already uses the current format" in result.output
    assert mock_req.post.call_count == 0, "nothing to write, so no prompt and no POST"


# ---------------------------------------------------------------------------
# --all
# ---------------------------------------------------------------------------
def test_all_upgrades_only_the_rows_whose_format_is_a_number_other_than_2(runner):
    """``format_version`` null is a Python workflow, which has no YAML format to upgrade,
    and 2 is already current. Everything else is a target."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(
            rows=[
                _row("old", 1),
                _row("current", 2),
                _row("scripted", None),
                _row("older", 1),
            ],
            previews={"old": _preview("old"), "older": _preview("older")},
        )
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 0, result.output
    assert _posted_names(mock_req) == ["old", "older"]
    assert "scripted" not in result.output
    assert "current" not in result.output


def test_all_with_nothing_to_upgrade_says_so_without_previewing(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(rows=[_row("current", 2), _row("scripted", None)])
        result = runner.invoke(workflow, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Every workflow already uses the current format." in result.output
    assert mock_req.get.call_count == 1, "the list call only; no row was a target"
    assert mock_req.post.call_count == 0


def test_all_json_with_nothing_to_upgrade_emits_an_empty_result(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(rows=[_row("scripted", None)])
        result = runner.invoke(workflow, ["upgrade", "--all", "--json", "--yes"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"upgraded": [], "message": "nothing to upgrade"}


# ---------------------------------------------------------------------------
# --json
# ---------------------------------------------------------------------------
def test_json_reports_one_entry_per_target_with_its_outcome(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(
            rows=[_row("old", 1), _row("stale", 1)],
            previews={
                "old": _preview("old"),
                "stale": _preview("stale", needs_upgrade=False),
            },
        )
        mock_req.post.return_value = _resp(200, _written("old", content_hash="c" * 64))
        result = runner.invoke(workflow, ["upgrade", "--all", "--json", "--yes"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "upgraded": [
            {
                "name": "old",
                "upgraded": True,
                "content_hash": "c" * 64,
                "removed_keys": [],
                "has_comments": False,
            },
            {
                "name": "stale",
                "upgraded": False,
                "reason": "already current",
                "removed_keys": [],
                "has_comments": False,
            },
        ]
    }


def test_json_never_prompts_and_prints_no_diff(runner):
    """``--json --yes`` is the machine surface: it writes without asking, and the only
    thing on stdout is the JSON object a caller parses. That object says what the rewrite
    dropped, since the diff and the comment note are not printed."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(
            previews={"old": _preview(removed_keys=["step 'first': when"], has_comments=True)}
        )
        mock_req.post.return_value = _resp(200, _written())
        result = runner.invoke(workflow, ["upgrade", "old", "--json", "--yes"])

    assert result.exit_code == 0, result.output
    assert mock_req.post.call_count == 1
    assert json.loads(result.output) == {
        "upgraded": [
            {
                "name": "old",
                "upgraded": True,
                "content_hash": "b" * 64,
                "removed_keys": ["step 'first': when"],
                "has_comments": True,
            }
        ]
    }


@pytest.mark.parametrize("target", [["old"], ["--all"]])
def test_json_without_yes_is_refused_before_any_request(runner, target):
    """``--json`` cannot ask, and the rewrite drops comments with no backup, so it writes
    only when ``--yes`` says so. The refusal is the authoring verbs' JSON envelope."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(workflow, ["upgrade", *target, "--json"])

    assert result.exit_code == 1
    assert json.loads(result.output) == {
        "ok": False,
        "class": "invalid_request",
        "message": "--json cannot ask before writing, so add --yes to write the upgrade",
    }
    assert mock_req.get.call_count == 0
    assert mock_req.post.call_count == 0


def test_json_errors_use_the_authoring_envelope(runner):
    """``create``, ``update`` and ``validate`` report a refusal under ``--json`` as one JSON
    document; ``upgrade`` does the same, for the preview and for the write."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={})
        missing = runner.invoke(workflow, ["upgrade", "missing", "--json", "--yes"])
    assert missing.exit_code == 1
    assert json.loads(missing.output) == {
        "ok": False,
        "class": "not_found",
        "status": 404,
        "message": "unknown workflow 'missing'",
    }

    detail = "workflow 'old' has changed on disk since it was read"
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(409, {"detail": detail})
        stale = runner.invoke(workflow, ["upgrade", "old", "--json", "--yes"])
    assert stale.exit_code == 1
    assert json.loads(stale.output) == {
        "ok": False,
        "class": "stale_hash",
        "status": 409,
        "message": detail,
    }


def test_json_errors_carry_the_kind_of_an_upgrade_409(runner):
    """The upgrade routes say which 409 it is. Only ``stale_hash`` is fixed by running
    again, so a same-stem ``.py`` file must not be reported as a stale file."""
    collision = {"message": "old.py and old.yaml both exist", "kind": "tier_collision"}
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(409, {"detail": collision})
        result = runner.invoke(workflow, ["upgrade", "old", "--json", "--yes"])
    assert result.exit_code == 1
    assert json.loads(result.output) == {
        "ok": False,
        "class": "tier_collision",
        "status": 409,
        "message": "old.py and old.yaml both exist",
    }


# ---------------------------------------------------------------------------
# --all goes on past a failure
# ---------------------------------------------------------------------------
def _all_with_one_failure(mock_req):
    """``aaa`` fails at the write (the 404 a name/file mismatch gave), ``bbb`` upgrades."""
    mock_req.get.side_effect = _route_get(
        rows=[_row("aaa", 1), _row("bbb", 1)],
        previews={"aaa": _preview("aaa"), "bbb": _preview("bbb")},
    )

    def _post(url, *args, **kwargs):
        if "/aaa/" in url:
            return _resp(404, {"detail": "unknown workflow 'aaa'"})
        return _resp(200, _written("bbb"))

    mock_req.post.side_effect = _post


def test_all_carries_on_past_a_failed_target_and_exits_1(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        _all_with_one_failure(mock_req)
        result = runner.invoke(workflow, ["upgrade", "--all", "--yes"])

    assert result.exit_code == 1
    assert _posted_names(mock_req) == ["aaa", "bbb"], "the failure does not stop bbb"
    assert "aaa: could not upgrade: unknown workflow 'aaa'" in result.output
    assert "upgraded 'bbb'" in result.output
    assert "Error: 1 of 2 workflows could not be upgraded" in result.output


def test_all_json_reports_every_result_after_a_failed_target(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        _all_with_one_failure(mock_req)
        result = runner.invoke(workflow, ["upgrade", "--all", "--json", "--yes"])

    assert result.exit_code == 1
    document = json.loads(result.output)
    assert document["ok"] is False
    assert document["upgraded"] == [
        {
            "name": "aaa",
            "upgraded": False,
            "error": {
                "ok": False,
                "class": "not_found",
                "status": 404,
                "message": "unknown workflow 'aaa'",
            },
        },
        {
            "name": "bbb",
            "upgraded": True,
            "content_hash": "b" * 64,
            "removed_keys": [],
            "has_comments": False,
        },
    ]


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------
def test_a_409_from_the_write_surfaces_the_servers_detail(runner):
    """The stale-hash refusal: the detail is what tells the operator to re-run the
    preview, so it has to reach them rather than a bare status number."""
    detail = "workflow 'old' changed since it was read; re-read it and retry"
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(409, {"detail": detail})
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert f"Error: {detail}" in result.output


def test_a_400_from_the_write_surfaces_the_servers_detail(runner):
    detail = "workflow 'old' already uses YAML format 2; there is nothing to upgrade"
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(400, {"detail": detail})
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code != 0
    assert f"Error: {detail}" in result.output


def test_a_write_status_with_no_detail_falls_back_to_the_status_number(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={"old": _preview()})
        mock_req.post.return_value = _resp(503, {})
        result = runner.invoke(workflow, ["upgrade", "old", "--yes"])

    assert result.exit_code != 0
    assert "Error: status 503" in result.output


def test_an_unknown_name_is_a_404_the_preview_reports_by_name(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = _route_get(previews={})
        result = runner.invoke(workflow, ["upgrade", "never", "--yes"])

    assert result.exit_code != 0
    assert "Error: unknown workflow 'never'" in result.output
    assert mock_req.post.call_count == 0


def test_a_400_from_the_preview_surfaces_the_servers_detail(runner):
    """A Python workflow has no YAML format: the preview is where that is refused."""
    detail = "workflow 'scripted' is a Python workflow, which has no YAML format"
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(400, {"detail": detail})
        result = runner.invoke(workflow, ["upgrade", "scripted", "--yes"])

    assert result.exit_code != 0
    assert f"Error: {detail}" in result.output
    assert mock_req.post.call_count == 0


# ---------------------------------------------------------------------------
# cao workflow validate on a file that needs an upgrade
# ---------------------------------------------------------------------------
_UPGRADE_REQUIRED = {
    "status": "upgrade_required",
    "reserved_notes": [],
    "errors": ["this workflow uses YAML format 1; upgrade it to format 2 before running it"],
    "format_version": 1,
    "removed_keys": ["step 'notify': when"],
}


def test_validate_exits_1_for_a_file_that_needs_an_upgrade(runner):
    """A run from this file is refused with 409, so a CI gate on validate must fail too."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _UPGRADE_REQUIRED)
        result = runner.invoke(workflow, ["validate", "old.yaml"])

    assert result.exit_code == 1
    assert "needs upgrade: this file uses YAML format 1." in result.output
    assert "cao workflow upgrade <name>" in result.output
    assert "the upgrade removes: step 'notify': when" in result.output
    assert "invalid" not in result.output


def test_validate_json_exits_1_for_a_file_that_needs_an_upgrade(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _UPGRADE_REQUIRED)
        result = runner.invoke(workflow, ["validate", "old.yaml", "--json"])

    assert result.exit_code == 1
    assert json.loads(result.output)["status"] == "upgrade_required"


@pytest.mark.parametrize("status", ["pass", "pass_reserved"])
def test_validate_still_exits_0_for_a_valid_file(runner, status):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, {"status": status, "reserved_notes": []})
        result = runner.invoke(workflow, ["validate", "new.yaml"])

    assert result.exit_code == 0, result.output
    assert "valid" in result.output
