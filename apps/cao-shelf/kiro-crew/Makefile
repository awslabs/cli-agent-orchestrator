# CAO Shelf for Kiro Crew: the App's checks, build and install. Run from apps/cao-shelf/kiro-crew/
# (or with make -f / -C from anywhere). The dev server, the isolated harness and the e2e journeys are
# in the example, examples/ui/apps/cao-shelf/kiro-crew/.
#
#   make check             all of: check-core, check-app, bundle-drift, check-ui, lint-sh
#   make check-core        the shared package's checks (../shelf-core: lint, mypy, tests with the floor, fixtures)
#   make check-app         ruff, black, isort and mypy of backend/ and tests/, and the App's own tests
#   make check-ui          typecheck, lint, component tests with the floors, build and the bundle guards (make ui-deps once)
#   make bundle-drift      the committed inputs hash is current, and a rebuild leaves ui/bundle unchanged (CI)
#   make lint-sh           shellcheck of install.sh
#   make build-ui          build ui/bundle/index.mjs      make ui-deps   npm ci in ui/
#   make real-install      ./install.sh into YOUR real Kiro Crew; needs REAL_KIROCREW=yes (see README)
#
# Variables: PY (python with ruff, black, isort, pytest, pytest-cov and jsonschema; the repository's
# dev environment has them: PY=../../../.venv/bin/python).

SHELL := /bin/bash
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
REPO := $(abspath $(HERE)../../..)
CORE := $(abspath $(HERE)../shelf-core)
PY ?= python3
# the root pyproject.toml is named, so a nearer pytest.ini cannot replace it
PYTEST ?= $(PY) -m pytest -p no:cacheprovider -c $(REPO)/pyproject.toml
# the repository's pytest addopts (coverage on src/) do not apply to this folder when run alone
PYTEST_FLAGS ?= -o addopts= -q

.PHONY: help check check-core check-app check-ui bundle-drift lint-sh build-ui ui-deps real-install

help:
	@sed -n '2,/^$$/p' $(firstword $(MAKEFILE_LIST)) | sed 's/^# \{0,1\}//'

check: check-core check-app bundle-drift check-ui lint-sh

check-core:
	$(MAKE) -C $(CORE) check PY="$(PY)"

# mypy: --config-file so a nearer mypy.ini cannot replace the repository's; MYPYPATH finds cao_shelf
check-app:
	cd $(HERE) && $(PY) -m ruff check backend tests
	cd $(HERE) && $(PY) -m black --check --config $(REPO)/pyproject.toml backend tests assets ui/scripts
	cd $(HERE) && $(PY) -m isort --check-only --settings-path $(REPO)/pyproject.toml backend tests assets ui/scripts
	@if $(PY) -c "import mypy" 2>/dev/null; then cd $(HERE) && MYPYPATH=$(CORE) $(PY) -m mypy --strict --config-file $(REPO)/mypy.ini backend/server.py; else echo "check-app: mypy not installed, skipped"; fi
	cd $(HERE) && $(PYTEST) $(PYTEST_FLAGS) tests

check-ui:
	cd $(HERE)ui && npm run check

build-ui:
	cd $(HERE)ui && npm run build

ui-deps:
	cd $(HERE)ui && npm ci

# the hash check comes first: the build rewrites it
bundle-drift:
	cd $(HERE)ui && python3 scripts/inputs_hash.py --check
	cd $(HERE)ui && npm run build
	cd $(HERE) && git diff --exit-code -- ui/bundle
	@# a file the build newly writes (a chunk, a CSS asset) is untracked, not a diff
	cd $(HERE) && test -z "$$(git status --porcelain -- ui/bundle)" || { git status --short -- ui/bundle; echo "bundle-drift: untracked files in ui/bundle"; exit 1; }

lint-sh:
	cd $(HERE) && shellcheck --norc -x -P SCRIPTDIR install.sh

real-install:
	@if [ "$(REAL_KIROCREW)" != "yes" ]; then \
	  echo "real-install installs into YOUR real Kiro Crew (HOME=$$HOME). Nothing ran."; \
	  echo "Read install.sh, then: make real-install REAL_KIROCREW=yes"; exit 2; fi
	cd $(HERE) && ./install.sh --trust-app
