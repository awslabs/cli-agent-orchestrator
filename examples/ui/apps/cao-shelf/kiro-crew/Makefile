# CAO Shelf for Kiro Crew, the example: look at the page, run it against an isolated Kiro Crew, and
# the e2e journeys. Run from examples/ui/apps/cao-shelf/kiro-crew/. The App itself (its checks,
# build and install) is in apps/cao-shelf/kiro-crew/.
#
#   make check-rig         the rig's own tests (fake CAO, mock model, dev server, owner_enable) and shellcheck
#   make dev               look at the page without Kiro Crew (fake CAO + real backend + SDK stub), port 8765
#   make harness-up / harness-down / harness-status   isolated Kiro Crew (5499) + scratch CAO (9990) + the App
#   make e2e               Playwright journeys against the harness (starts and stops it unless SHELF_E2E_KEEP=1)
#   make install-isolated  the App's install.sh into the ISOLATED home only (never your real Kiro Crew)
#
# Variables: SHELF_SCRATCH (scratch root, default ~/kc-shelf-e2e; never /tmp), PY (python), PLAYWRIGHT_BROWSERS_PATH.
# The dev server and the rig need the App's page built and its dependencies installed once:
# make -C ../../../../../apps/cao-shelf/kiro-crew ui-deps build-ui

SHELL := /bin/bash
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
REPO := $(abspath $(HERE)../../../../..)
APP := $(REPO)/apps/cao-shelf/kiro-crew
SHELF_SCRATCH ?= $(HOME)/kc-shelf-e2e
export SHELF_SCRATCH
PY ?= python3
PYTEST ?= $(PY) -m pytest -p no:cacheprovider
# the repository's pytest addopts (coverage on src/) do not apply to this folder when run alone
PYTEST_FLAGS ?= -o addopts= -q
PW_PY ?= $(PY)
RIG := e2e/rig

.PHONY: help check-rig lint-sh dev harness-up harness-down harness-status e2e install-isolated

help:
	@sed -n '2,/^$$/p' $(firstword $(MAKEFILE_LIST)) | sed 's/^# \{0,1\}//'

# -c: the owned e2e/pytest.ini decides what counts as a test, not a nearer config file
check-rig: lint-sh
	cd $(HERE) && $(PYTEST) -c e2e/pytest.ini $(PYTEST_FLAGS) $(RIG) --ignore=$(RIG)/dev_host

lint-sh:
	cd $(HERE) && shellcheck --norc -x -P SCRIPTDIR $(RIG)/*.sh

dev:
	cd $(HERE) && $(PY) $(RIG)/dev_server.py $(DEV_ARGS)

harness-up:
	cd $(HERE) && $(RIG)/harness.sh up $(HARNESS_ARGS)

harness-down:
	cd $(HERE) && $(RIG)/harness.sh down

harness-status:
	cd $(HERE) && $(RIG)/harness.sh status

e2e:
	cd $(HERE) && $(PW_PY) -m pytest -c e2e/pytest.ini e2e/tests -m e2e -q

install-isolated:
	cd $(HERE) && $(RIG)/kc.sh $(APP)/install.sh --trust-app
