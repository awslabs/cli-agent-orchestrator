# CAO Shelf for Hermes: the plugin's checks and build. Run from apps/cao-shelf/hermes/
# (or with make -f / -C from anywhere).
#
#   make check         all of: check-ui, bundle-drift
#   make check-ui      typecheck, lint, unit tests with the floors, build and the bundle guard (make ui-deps once)
#   make bundle-drift  the committed inputs hash is current, and a rebuild leaves desktop/ unchanged (CI)
#   make lint-sh       shellcheck of install.sh
#   make install-rig   install.sh against a real, isolated Hermes; Linux only; needs HERMES_AGENT_DIR (see README)
#   make build-ui      build desktop/plugin.js      make ui-deps   npm ci in ui/

SHELL := /bin/bash
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
HASHER := $(abspath $(HERE)../kiro-crew/ui/scripts/inputs_hash.py)

.PHONY: help check check-ui bundle-drift build-ui ui-deps lint-sh install-rig

help:
	@sed -n '2,/^$$/p' $(firstword $(MAKEFILE_LIST)) | sed 's/^# \{0,1\}//'

check: check-ui bundle-drift

check-ui:
	cd $(HERE)ui && npm run check

build-ui:
	cd $(HERE)ui && npm run build

ui-deps:
	cd $(HERE)ui && npm ci

bundle-drift:
	cd $(HERE)ui && python3 $(HASHER) --stamp ../desktop/.inputs-sha256 --check .
	cd $(HERE)ui && npm run build
	cd $(HERE) && git diff --exit-code -- desktop
	@cd $(HERE) && test -z "$$(git status --porcelain -- desktop)" || { git status --short -- desktop; echo "bundle-drift: untracked files in desktop"; exit 1; }

lint-sh:
	cd $(HERE) && shellcheck --norc -x -P SCRIPTDIR install.sh

install-rig:
	@test -n "$(HERMES_AGENT_DIR)" || { echo "Set HERMES_AGENT_DIR to a Hermes Agent checkout with .venv/bin/hermes"; exit 2; }
	@test -f /proc/self/environ || { echo "install-rig is Linux only: it finds the run's Hermes processes in /proc"; exit 2; }
	cd $(HERE)../../.. && HERMES_AGENT_DIR="$(HERMES_AGENT_DIR)" CAO_SHELF_NO_SKIPS=1 uv run pytest -m e2e \
	  apps/cao-shelf/hermes/tests/test_hermes_install_rig.py -o addopts= -p no:cacheprovider
