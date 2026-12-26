# Released database schemas

These DDL-only fixtures come from each release's own `init_db()`, run offline
with isolated homes. The beta fixture comes from a pinned commit. Run
`python test/fixtures/db_schemas/generate.py` from the repository root after
installing dev dependencies with `uv sync --all-extras --group dev`.
The generator creates detached scratch worktrees, uses a clean subprocess
environment and removes each worktree and temporary home when done. Repeated
runs use fresh isolated homes. SQL files contain no data.
The chained fixtures capture one database after 2.5.5 and again after 2.7.0,
starting at 2.4.1 and running each selected release in order.

The 2.7.0 and 3.0-beta1 fixtures enable memory mentions through
`settings.json` and call the three backlog schema initializers in server startup
order. The 2.7.0 default fixture comes from a second, fresh home with those
features off. Task tables appear in both 2.7.0 fixtures because that release
creates them in `init_db()`, even with tasks off.
