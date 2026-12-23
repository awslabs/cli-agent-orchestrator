# CAO Shelf (Kiro Crew App)

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a Kiro Crew App that shows every CAO session as one card, sorted
into four tiers: **Needs you**, **Live**, **Parked** and **Stale**. One glance answers three
questions: does anything need me, what is working, and what has been idle for days.

A card is one CAO session. The title is the session's conductor (the first agent, which hands
work out). The helpers (agents that work for it) are small chips. From the page you can ask a conductor, answer a waiting helper, start a session, and
remote control a session from a Kiro Crew chat. You can also clean up stale sessions
behind a listed and confirmed stop.

The backend is a small, stdlib-only Python process that polls CAO on loopback. The page is a
prebuilt React bundle. CAO stays the source of truth: the App keeps no orchestration state
of its own.

For install, configure, remote control, troubleshooting and the full reference, see the
[comprehensive documentation](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md) in
the example folder. For the short task guide, see
[Kiro Crew](../../../docs/kiro-crew.md) in CAO's docs.

## Version

`app.json` and `package.json` carry the version (0.2.0). The shared package
[`cao_shelf.__version__`](../shelf-core/cao_shelf/__init__.py) is the same value. The
manifest test checks that they match.

## Files

| Path | Contents |
|---|---|
| `app.json`, `package.json`, `install.sh`, `Makefile` | The App's manifest, version and installer |
| `backend/server.py` | The entry point Kiro Crew starts; it adds `shelf-core/` to `sys.path` in the repository or its own `backend/` when installed (where `install.sh` puts the shared package), then calls `cao_shelf.http.main` |
| [`ui/`](ui/README.md) | The page (React) and its committed bundle |
| `agents/cao-remote-control.json` | The remote-control relay agent (prompt and its four tools) |
| `tests/` | The App's own tests: installer, manifest, entry point, remote-control texts |
| [`../shelf-core/`](../shelf-core/README.md) | The shared `cao_shelf` package, [api-contract.md](../shelf-core/api-contract.md), [schemas/](../shelf-core/schemas/), fixtures and their tests |
| [Documentation and examples](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md) | Install, configure, architecture, security, guided tour, remote control, troubleshooting, design and e2e |

## Develop and test

Run the App's checks from this folder (`make help` lists the targets):

```bash
make check             # all of: check-core, check-app, bundle-drift, check-ui, lint-sh
make check-core        # the shared package (../shelf-core): lint, mypy, tests with the floor, fixtures
make check-app         # ruff, black, isort and mypy of backend/ and tests/, and the App's own tests
make check-ui          # typecheck, lint, component tests with the floors, build, bundle guards (make ui-deps once)
make bundle-drift      # the committed inputs hash is current, and a rebuild leaves ui/bundle unchanged
make lint-sh           # shellcheck of install.sh
make build-ui          # build ui/bundle/index.mjs
```

These targets need `ruff`, `black`, `isort`, `pytest` and `pytest-cov` (for the coverage
floor; and `jsonschema` for the contract tests) importable by `PY` (default `python3`). Run
`make check PY=/path/to/venv/bin/python` for a venv. The CAO repository's dev environment
(`uv sync --dev` at the root, then `PY=../../../.venv/bin/python`) has all of them. The CAO
repository's CI runs the same tools through `uv run`.

Check the Markdown links with CAO's validator, which also runs in CI. Run from the repository
root. It prints nothing when every relative link and heading fragment resolves:

```bash
uv run python scripts/validate_markdown_links.py
```
