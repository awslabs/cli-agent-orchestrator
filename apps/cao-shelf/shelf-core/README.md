# CAO Shelf core

The shelf rules in one Python package, `cao_shelf`, shared by every host of the CAO Shelf. A host
adds only its page and the HTTP routes it serves; it does not copy this package.

| Host | How it uses `cao_shelf` |
|------|-------------------------|
| [Kiro Crew](../kiro-crew/README.md) | `install.sh` copies `cao_shelf/` into the installed App's `backend/`; run from the repository, `backend/server.py` imports it from here |
| [Hermes](../hermes/README.md) | `dashboard/plugin_api.py` imports it from here |

Version: `cao_shelf.__version__` (in [`cao_shelf/__init__.py`](cao_shelf/__init__.py)). The Kiro
Crew App's `app.json` and `package.json` carry the same version, and its manifest test checks that.

| Path | Contents |
|------|----------|
| `cao_shelf/` | The package: CAO client, poller, tiers, actions (ask, answer, start, stop), relays, the HTTP layer |
| [api-contract.md](api-contract.md), [schemas/](schemas/) | The contract between the backend and every page; the Kiro Crew page generates its types from the schemas |
| [fixtures/](fixtures/README.md) | Invented CAO data and the expected shelf output, made by `fixtures/_gen/make_fixtures.py` |
| `scripts/check_fixtures.py` | The committed fixtures equal the generator output and validate against `schemas/` |
| `tests/` | The package's tests; `cao_shelf_support.py` is shared with the Kiro Crew App's tests |
| [README-dev.md](README-dev.md) | Notes for working on the package |

Run the checks from this folder (`make help` lists the targets):

```bash
make check PY=../../../.venv/bin/python   # ruff, black, isort, mypy --strict, tests with the 91% floor, fixtures
```

CI runs the same checks in the "CAO Shelf apps" job, and runs the tests again on Python 3.11.
