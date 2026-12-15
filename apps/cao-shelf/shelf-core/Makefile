# CAO Shelf core: the shared cao_shelf package, its schemas, fixtures and tests. Run from
# apps/cao-shelf/shelf-core/ (or with make -f / -C from anywhere).
#
#   make check             lint, type check, the tests with the coverage floor, and the fixtures check
#   make lint              ruff, black, isort
#   make typecheck         mypy --strict, with the repository's mypy.ini (when mypy is installed)
#   make test              the tests, with the same coverage floor as CI (line and branch combined)
#   make check-fixtures    the committed fixtures equal the generator output and validate against schemas/
#   make fixtures          regenerate fixtures in place (a contract change: schemas/ and api-contract.md move with it)
#
# Variables: PY (python with ruff, black, isort, pytest, pytest-cov and jsonschema; the repository's
# dev environment has them: PY=../../../.venv/bin/python).

SHELL := /bin/bash
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
REPO := $(abspath $(HERE)../../..)
PY ?= python3
# the root pyproject.toml is named, so a nearer pytest.ini cannot replace it
PYTEST ?= $(PY) -m pytest -p no:cacheprovider -c $(REPO)/pyproject.toml
# the repository's pytest addopts (coverage on src/) do not apply to this folder when run alone
PYTEST_FLAGS ?= -o addopts= -q
# the same floor as the cao-shelf-apps CI job
COV_FLAGS ?= --cov=cao_shelf --cov-branch --cov-report=term --cov-fail-under=91

.PHONY: help check lint typecheck test check-fixtures fixtures

help:
	@sed -n '2,/^$$/p' $(firstword $(MAKEFILE_LIST)) | sed 's/^# \{0,1\}//'

check: lint typecheck test check-fixtures

lint:
	cd $(HERE) && $(PY) -m ruff check cao_shelf tests scripts
	cd $(HERE) && $(PY) -m black --check --config $(REPO)/pyproject.toml cao_shelf tests scripts fixtures/_gen
	cd $(HERE) && $(PY) -m isort --check-only --settings-path $(REPO)/pyproject.toml cao_shelf tests scripts fixtures/_gen

# --config-file: a mypy.ini nearer this folder must not replace the repository's settings
typecheck:
	@if $(PY) -c "import mypy" 2>/dev/null; then cd $(HERE) && $(PY) -m mypy --strict --config-file $(REPO)/mypy.ini cao_shelf; else echo "typecheck: mypy not installed, skipped"; fi

test:
	cd $(HERE) && $(PYTEST) $(PYTEST_FLAGS) $(COV_FLAGS) tests

check-fixtures:
	cd $(HERE) && $(PY) scripts/check_fixtures.py

fixtures:
	cd $(HERE) && $(PY) fixtures/_gen/make_fixtures.py
