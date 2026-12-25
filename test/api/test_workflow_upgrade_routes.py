"""The YAML format-2 upgrade routes, and the run routes' refusal of a format-1 file.

``GET /workflows/{name}/upgrade`` previews the upgrade without writing it;
``POST /workflows/{name}/upgrade`` writes exactly that preview, gated on the preview's
``content_hash``. These tests drive the HTTP surface because the transport and its status
mapping are the deliverable: the service functions and the grammar are tested on their own
in ``test/services/`` and ``test/models/``.

The run routes are included here rather than in ``test_workflow_runs.py`` because the
refusal is the other half of the same contract: an old file does not run, and the refusal
names the upgrade these routes perform. Those tests use a REAL file on disk (no patched
resolver), which is the only way the refusal can be observed where it actually lives.

Fixtures mirror ``test_workflow_spec_yaml_endpoints.py`` (``spec_dir`` under ``Path.home()``,
a local ``client``) and, for the run refusal, ``test_workflow_runs.py``.
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.constants import WORKFLOW_FORMAT_VERSION
from cli_agent_orchestrator.models.workflow import WorkflowSpec, validate_spec_text
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.services import workflow_journal

PYTHON_GOOD = 'def main():\n    """A spec that lints clean."""\n    return {"ok": True}\n'


def _format_1_yaml(name: str, *, comment: bool = False, extra_keys: bool = False) -> str:
    """A spec written before ``next`` existed: no ``version``, no ``next`` on any step."""
    head = "# the comment an upgrade cannot keep\n" if comment else ""
    top_extra = "retry: true\n" if extra_keys else ""
    step_extra = "    timeout: 30\n" if extra_keys else ""
    return (
        head + f"name: {name}\n"
        "description: written before next existed\n"
        "mode: sequential\n" + top_extra + "steps:\n"
        "  - id: first\n"
        "    provider: claude_code\n"
        "    agent: developer\n"
        "    prompt: do the first thing\n" + step_extra + "  - id: second\n"
        "    provider: claude_code\n"
        "    agent: reviewer\n"
        "    prompt: do the second thing\n"
    )


def _format_2_yaml(name: str, prompt: str = "do it") -> str:
    """A spec already in the current format: ``version: 2`` and an explicit ``next``."""
    return (
        "version: 2\n"
        f"name: {name}\n"
        "description: already current\n"
        "mode: sequential\n"
        "steps:\n"
        "  - id: only-step\n"
        "    provider: claude_code\n"
        "    agent: developer\n"
        f"    prompt: {prompt}\n"
        "    next:\n"
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_YAML_WRITE_KEYS = {"name", "path", "content_hash", "findings", "status", "reserved_notes"}
_PREVIEW_KEYS = {
    "name",
    "path",
    "from_version",
    "to_version",
    "needs_upgrade",
    "source",
    "upgraded_source",
    "removed_keys",
    "has_comments",
    "content_hash",
}


@pytest.fixture()
def spec_dir(monkeypatch: pytest.MonkeyPatch):
    """Isolate ``WORKFLOW_SPEC_DIR``; the routes take no caller-supplied destination.

    Under ``Path.home()`` rather than ``tmp_path`` for the reason
    ``test_workflow_spec_yaml_endpoints.py`` does it: the spec directory goes through the
    shared working-directory validator, which refuses the blocked system paths that a
    macOS ``tmp_path`` resolves under.
    """
    base = Path.home() / ".cao-test-wf-upgrade-api" / uuid.uuid4().hex
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.WORKFLOW_SPEC_DIR",
        base,
        raising=True,
    )
    yield base
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture()
def client():
    app.state.plugin_registry = PluginRegistry()
    return TestClient(app, base_url="http://localhost")


def _write(spec_dir: Path, filename: str, source: str) -> Path:
    path = spec_dir / filename
    path.write_text(source)
    return path


# ---------------------------------------------------------------------------
# GET /workflows/{name}/upgrade
# ---------------------------------------------------------------------------
def test_the_preview_of_a_format_1_file_carries_both_texts_and_both_versions(client, spec_dir):
    source = _format_1_yaml("old")
    path = _write(spec_dir, "old.yaml", source)

    resp = client.get("/workflows/old/upgrade")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == _PREVIEW_KEYS
    assert body["name"] == "old"
    assert body["path"] == str(path.resolve())
    assert (body["from_version"], body["to_version"]) == (1, WORKFLOW_FORMAT_VERSION)
    assert body["needs_upgrade"] is True
    assert body["source"] == source
    assert body["content_hash"] == _sha(path.read_bytes())


def test_the_previewed_upgrade_adds_version_2_and_a_next_per_step(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))

    upgraded = client.get("/workflows/old/upgrade").json()["upgraded_source"]

    assert upgraded.startswith("version: 2\n")
    result, spec = validate_spec_text(upgraded)
    assert (result.status, result.format_version) == ("pass", 2)
    assert [(step.id, step.next) for step in spec.steps] == [("first", "second"), ("second", None)]


def test_the_preview_writes_nothing(client, spec_dir):
    source = _format_1_yaml("old")
    path = _write(spec_dir, "old.yaml", source)

    assert client.get("/workflows/old/upgrade").status_code == 200

    assert path.read_text() == source
    assert sorted(p.name for p in spec_dir.iterdir()) == ["old.yaml"]


def test_the_preview_lists_the_keys_the_upgrade_removes(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old", extra_keys=True))

    body = client.get("/workflows/old/upgrade").json()

    assert body["removed_keys"] == ["retry", "step 'first': timeout"]
    assert "retry" not in body["upgraded_source"]
    assert "timeout" not in body["upgraded_source"]


def test_the_preview_warns_when_the_file_has_a_comment(client, spec_dir):
    _write(spec_dir, "commented.yaml", _format_1_yaml("commented", comment=True))

    body = client.get("/workflows/commented/upgrade").json()

    assert body["has_comments"] is True
    assert "#" not in body["upgraded_source"], "the rewritten text is what the warning is about"


def test_a_format_1_file_without_comments_reports_has_comments_false(client, spec_dir):
    _write(spec_dir, "plain.yaml", _format_1_yaml("plain"))

    assert client.get("/workflows/plain/upgrade").json()["has_comments"] is False


def test_the_preview_of_a_current_file_needs_no_upgrade_and_echoes_its_own_text(client, spec_dir):
    source = _format_2_yaml("current")
    _write(spec_dir, "current.yaml", source)

    body = client.get("/workflows/current/upgrade").json()

    assert body["needs_upgrade"] is False
    assert body["from_version"] == WORKFLOW_FORMAT_VERSION
    assert body["upgraded_source"] == source == body["source"]
    assert body["removed_keys"] == []
    assert body["has_comments"] is False, "nothing is rewritten, so no comment is at risk"


def test_the_preview_of_an_unknown_name_is_404(client, spec_dir):
    resp = client.get("/workflows/never/upgrade")

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "unknown workflow 'never'"


def test_the_preview_of_a_python_workflow_is_400(client, spec_dir):
    _write(spec_dir, "scripted.py", PYTHON_GOOD)

    resp = client.get("/workflows/scripted/upgrade")

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == (
        "workflow 'scripted' is a Python workflow, which has no YAML format"
    )


# ---------------------------------------------------------------------------
# POST /workflows/{name}/upgrade
# ---------------------------------------------------------------------------
def test_the_upgrade_writes_the_previewed_text_and_returns_the_write_body(client, spec_dir):
    path = _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    preview = client.get("/workflows/old/upgrade").json()

    resp = client.post("/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == _YAML_WRITE_KEYS
    assert body["name"] == "old"
    assert (body["status"], body["findings"], body["reserved_notes"]) == ("pass", [], [])
    assert path.read_text() == preview["upgraded_source"]
    assert body["content_hash"] == _sha(path.read_bytes())


def test_the_upgraded_file_starts_with_version_2_and_validates_pass(client, spec_dir):
    path = _write(spec_dir, "old.yaml", _format_1_yaml("old", comment=True, extra_keys=True))
    preview = client.get("/workflows/old/upgrade").json()

    assert (
        client.post(
            "/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]}
        ).status_code
        == 200
    )

    on_disk = path.read_text()
    assert on_disk.startswith("version: 2\n")
    result, _spec = validate_spec_text(on_disk)
    assert (result.status, result.format_version, result.errors) == ("pass", 2, [])


def test_after_the_upgrade_the_get_reports_the_file_as_current(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    before = client.get("/workflows/old").json()
    assert (before["format_version"], before["needs_upgrade"]) == (1, True)
    preview = client.get("/workflows/old/upgrade").json()

    assert (
        client.post(
            "/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]}
        ).status_code
        == 200
    )

    after = client.get("/workflows/old").json()
    assert (after["format_version"], after["needs_upgrade"]) == (WORKFLOW_FORMAT_VERSION, False)
    assert set(after) == set(WorkflowSpec.model_fields) | {
        "path",
        "source",
        "content_hash",
        "format_version",
        "needs_upgrade",
    }


def test_the_second_upgrade_of_the_same_file_is_400_already_current(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    preview = client.get("/workflows/old/upgrade").json()
    written = client.post(
        "/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]}
    ).json()

    resp = client.post("/workflows/old/upgrade", json={"expected_hash": written["content_hash"]})

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == (
        f"workflow 'old' already uses YAML format {WORKFLOW_FORMAT_VERSION}; "
        "there is nothing to upgrade"
    )


def test_an_upgrade_of_a_file_already_in_the_current_format_is_400(client, spec_dir):
    source = _format_2_yaml("current")
    path = _write(spec_dir, "current.yaml", source)

    resp = client.post(
        "/workflows/current/upgrade", json={"expected_hash": _sha(path.read_bytes())}
    )

    assert resp.status_code == 400, resp.text
    assert "there is nothing to upgrade" in resp.json()["detail"]
    assert path.read_text() == source


def test_a_stale_hash_is_409_and_leaves_the_file(client, spec_dir):
    path = _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    stale = client.get("/workflows/old/upgrade").json()["content_hash"]
    edited = _format_1_yaml("old") + "# edited after the preview was read\n"
    path.write_text(edited)

    resp = client.post("/workflows/old/upgrade", json={"expected_hash": stale})

    assert resp.status_code == 409, resp.text
    assert path.read_text() == edited, "a file changed since the preview is never upgraded unseen"
    detail = resp.json()["detail"]
    assert detail["kind"] == "stale_hash", "only this 409 is fixed by reading the upgrade again"
    assert "has changed on disk" in detail["message"]


def test_a_py_file_with_the_same_stem_is_a_409_of_its_own_kind(client, spec_dir):
    path = _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    preview = client.get("/workflows/old/upgrade").json()
    _write(spec_dir, "old.py", PYTHON_GOOD)

    resp = client.post("/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]})

    assert resp.status_code == 409, resp.text
    assert (
        resp.json()["detail"]["kind"] == "tier_collision"
    ), "reading the upgrade again cannot fix a same-stem .py file, so it is not stale_hash"
    assert resp.json()["detail"]["message"]
    assert path.read_text() == _format_1_yaml("old")


def test_a_hash_that_was_never_this_file_is_409(client, spec_dir):
    source = _format_1_yaml("old")
    path = _write(spec_dir, "old.yaml", source)

    resp = client.post("/workflows/old/upgrade", json={"expected_hash": "0" * 64})

    assert resp.status_code == 409, resp.text
    assert path.read_text() == source


def test_the_upgrade_of_an_unknown_name_is_404(client, spec_dir):
    resp = client.post("/workflows/never/upgrade", json={"expected_hash": "0" * 64})

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "unknown workflow 'never'"


def test_the_upgrade_of_a_python_workflow_is_400(client, spec_dir):
    _write(spec_dir, "scripted.py", PYTHON_GOOD)

    resp = client.post("/workflows/scripted/upgrade", json={"expected_hash": "0" * 64})

    assert resp.status_code == 400, resp.text
    assert "is a Python workflow" in resp.json()["detail"]
    assert (spec_dir / "scripted.py").read_text() == PYTHON_GOOD


def test_the_upgrade_writes_a_file_whose_name_differs_from_its_workflow_name(client, spec_dir):
    """``nightly.yaml`` holding ``name: nightly-check`` lists, previews and runs by its
    name. The upgrade writes that same file, under its own file name, and creates none."""
    path = _write(spec_dir, "nightly.yaml", _format_1_yaml("nightly-check"))
    preview = client.get("/workflows/nightly-check/upgrade").json()
    assert preview["path"] == str(path.resolve())

    resp = client.post(
        "/workflows/nightly-check/upgrade", json={"expected_hash": preview["content_hash"]}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["path"] == str(path.resolve())
    assert path.read_text() == preview["upgraded_source"]
    assert sorted(p.name for p in spec_dir.iterdir() if not p.name.startswith(".")) == [
        "nightly.yaml"
    ]
    rows = {row["name"]: row for row in client.get("/workflows").json()}
    assert rows["nightly-check"]["format_version"] == WORKFLOW_FORMAT_VERSION


def test_a_stale_hash_on_a_mismatched_file_name_is_409_and_leaves_the_file(client, spec_dir):
    path = _write(spec_dir, "nightly.yaml", _format_1_yaml("nightly-check"))
    stale = client.get("/workflows/nightly-check/upgrade").json()["content_hash"]
    edited = _format_1_yaml("nightly-check") + "# edited after the preview was read\n"
    path.write_text(edited)

    resp = client.post("/workflows/nightly-check/upgrade", json={"expected_hash": stale})

    assert resp.status_code == 409, resp.text
    assert path.read_text() == edited


def test_the_upgrade_body_requires_the_hash(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))

    resp = client.post("/workflows/old/upgrade", json={})

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# GET /workflows — the format each row is in
# ---------------------------------------------------------------------------
def test_each_listed_row_carries_the_format_its_file_is_in(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    _write(spec_dir, "current.yaml", _format_2_yaml("current"))
    _write(spec_dir, "scripted.py", PYTHON_GOOD)

    rows = {row["name"]: row for row in client.get("/workflows").json()}

    assert rows["old"]["format_version"] == 1
    assert rows["current"]["format_version"] == WORKFLOW_FORMAT_VERSION
    assert rows["scripted"]["format_version"] is None, "a Python workflow has no YAML format"


def test_an_upgraded_row_lists_as_current(client, spec_dir):
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    preview = client.get("/workflows/old/upgrade").json()
    client.post("/workflows/old/upgrade", json={"expected_hash": preview["content_hash"]})

    rows = {row["name"]: row for row in client.get("/workflows").json()}

    assert rows["old"]["format_version"] == WORKFLOW_FORMAT_VERSION


# ---------------------------------------------------------------------------
# The run routes refuse a stored format-1 file
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_run_of_a_stored_format_1_file_is_409_naming_the_upgrade(client, spec_dir, route):
    """A file valid in the old format does not run: it runs once it is upgraded.

    The refusal names both ways to perform the upgrade, because the detail is all a CLI
    caller or the Workflows page has to act on.
    """
    source = _format_1_yaml("old")
    path = _write(spec_dir, "old.yaml", source)
    run_id = f"upgrade-refused-{uuid.uuid4().hex[:12]}"

    resp = client.post(route, json={"name_or_path": "old", "inputs": {}, "run_id": run_id})

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "uses YAML format 1" in detail
    assert f"this CAO runs format {WORKFLOW_FORMAT_VERSION}" in detail
    assert "cao workflow upgrade old" in detail
    assert "Upgrade button" in detail
    assert path.read_text() == source, "a refused run never rewrites the spec"


@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_refused_run_journals_nothing(client, spec_dir, route):
    """The refusal precedes every write, so no RUNNING row is left behind to poll."""
    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    run_id = f"upgrade-refused-{uuid.uuid4().hex[:12]}"

    assert (
        client.post(route, json={"name_or_path": "old", "inputs": {}, "run_id": run_id}).status_code
        == 409
    )

    assert workflow_journal.get_run(run_id) is None
    assert workflow_journal.get_steps(run_id) == []


def _upgrade_in_place(client: TestClient, name: str) -> None:
    preview = client.get(f"/workflows/{name}/upgrade").json()
    assert (
        client.post(
            f"/workflows/{name}/upgrade", json={"expected_hash": preview["content_hash"]}
        ).status_code
        == 200
    )


def test_the_blocking_route_reaches_the_engine_once_the_file_is_upgraded(
    client, spec_dir, monkeypatch
):
    """The refusal is about the FILE's format, not about the name: upgrade it and the
    same name resolves, with the upgraded spec handed to the engine.

    The engine is mocked, as in ``test_workflow_runs.py`` — no real terminals. It raises
    so the drive stops at the one line that matters, and the captured spec is the proof
    the format gate let the run through.
    """
    from cli_agent_orchestrator.services import workflow_service

    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    _upgrade_in_place(client, "old")

    started: dict = {}

    async def _fake_start(spec, inputs, run_id):
        started["name"] = spec.name
        started["version"] = spec.version
        started["next"] = [step.next for step in spec.steps]
        raise workflow_service.WorkflowEngineError("stopped: the format gate is what this tests")

    monkeypatch.setattr(workflow_service, "start_run", _fake_start)

    resp = client.post("/workflows/runs", json={"name_or_path": "old", "inputs": {}})

    assert resp.status_code == 500, resp.text
    assert started == {"name": "old", "version": 2, "next": ["second", None]}


def test_the_submit_route_accepts_the_upgraded_file_and_journals_the_run(
    client, spec_dir, monkeypatch
):
    """The other half of the gate: the async spine acks the upgraded file with a 202 and
    a durable row, where the format-1 file was refused with nothing journaled."""
    from cli_agent_orchestrator.models.workflow import RunState
    from cli_agent_orchestrator.services import workflow_service

    _write(spec_dir, "old.yaml", _format_1_yaml("old"))
    _upgrade_in_place(client, "old")

    async def _fake_prepared(record):
        record.state = RunState.COMPLETED
        record.finished_at = workflow_service._now()
        workflow_journal.update_run_state(
            record.run_id, RunState.COMPLETED.value, record.finished_at
        )

    monkeypatch.setattr(workflow_service, "start_run_prepared", _fake_prepared)
    run_id = f"ran-{uuid.uuid4().hex[:12]}"

    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "old", "inputs": {}, "run_id": run_id}
    )

    assert resp.status_code == 202, resp.text
    row = workflow_journal.get_run(run_id)
    assert row is not None and row.workflow_name == "old"
    assert {step.step_id for step in workflow_journal.get_steps(run_id)} == {"first", "second"}


# ---------------------------------------------------------------------------
# POST /workflows/validate — a Python script has no YAML format
# ---------------------------------------------------------------------------
def test_validating_a_python_script_reports_no_yaml_format(client):
    """Its ``GET /workflows`` row says ``format_version`` is null; validate agrees."""
    resp = client.post("/workflows/validate", json={"source": PYTHON_GOOD, "tier": "python"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pass"
    assert resp.json()["format_version"] is None


def test_validating_a_py_path_reports_no_yaml_format(client, spec_dir):
    path = _write(spec_dir, "scripted.py", PYTHON_GOOD)

    resp = client.post("/workflows/validate", json={"path": str(path)})

    assert resp.status_code == 200, resp.text
    assert resp.json()["tier"] == "script"
    assert resp.json()["format_version"] is None


def test_validating_yaml_still_reports_its_format(client):
    resp = client.post("/workflows/validate", json={"source": _format_2_yaml("x"), "tier": "yaml"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["format_version"] == WORKFLOW_FORMAT_VERSION
