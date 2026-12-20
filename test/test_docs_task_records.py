"""Task documentation stays discoverable and describes the supported transitions."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_task_routes_are_an_http_family_with_all_create_fields():
    api = (ROOT / "docs/api.md").read_text()
    families = api.split("## HTTP route families", 1)[1].split("\n## ", 1)[0]
    assert "### Task records (opt-in)" in families
    section = families.split("### Task records (opt-in)", 1)[1].split("\n### ", 1)[0]
    assert "`correlation`" in section
    assert "- `GET /tasks`" in section
    assert "- `POST /tasks" in section


def test_tasks_setting_is_in_schema_and_sections():
    configuration = (ROOT / "docs/configuration.md").read_text()
    schema = configuration.split("## settings.json schema", 1)[1].split("```", 2)[1]
    assert '"tasks": {' in schema
    assert "### Tasks (`tasks`)" in configuration.split("## Sections", 1)[1].split("\n## ", 1)[0]
    assert "and `tasks` blocks are read outside" in configuration


def test_task_docs_name_held_exit_and_acceptance_evaluation():
    tasks = (ROOT / "docs/tasks.md").read_text()
    text = " ".join(tasks.lower().split())
    assert "held task can only be cancelled" in text
    assert "accepting runs the frozen check" in text
    assert "task not open for acceptance" in text
    assert "an acceptance covers the report it answers" in text
    assert "each new `reported_done`, even one with nothing changed, needs a new acceptance" in text
    assert "POST /tasks/{task_id}/evaluate" in tasks
    assert "POST /tasks/TASK_ID/evaluate?caller_id=OWNER_TERMINAL_ID" in tasks
    assert "reported_done" in tasks


def test_task_history_docs_describe_mirror_and_launch_join():
    tasks = (ROOT / "docs/tasks.md").read_text()
    feature_map = (ROOT / "docs/feature-map/server-and-health.md").read_text()
    for text in (tasks, feature_map):
        assert "worker_launch_id" in text
        assert "spawn_edges.launch_id" in text
        assert "cao_events" in text
        assert "events disabled" in text or "event store is off" in text
        assert "not forwarded" not in text


def test_task_history_docs_name_the_shipped_event_store_setting():
    tasks = (ROOT / "docs/tasks.md").read_text()
    assert "`events.enabled`" in tasks
    assert "`CAO_EVENTS_ENABLED`" in tasks
    assert "on by default" in tasks
    assert "[event store](event-store.md)" in tasks
    assert "data_foundation.events.enabled" not in tasks


def test_task_docs_walkthrough_and_unbounded_retention_policy():
    tasks = (ROOT / "docs/tasks.md").read_text()
    walkthrough = tasks.split("## Walkthrough", 1)[1].split("\n## ", 1)[0]
    assert all(f"{step}." in walkthrough for step in range(1, 8))
    for phrase in (
        "task_create",
        "/tasks",
        "/approve",
        "caller_id",
        "task_id",
        "reported_done",
        "/evaluate",
        "cao task accept",
        "done",
    ):
        assert phrase in walkthrough
    assert "unbounded" in tasks
    assert "no retention or pruning" in tasks


def test_cli_help_documents_settings_read():
    cli = (ROOT / "src/cli_agent_orchestrator/cli/main.py").read_text()
    assert "settings.json" in cli.split('"""', 2)[1]
