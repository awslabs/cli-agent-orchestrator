# CAO Shelf for Hermes: the plugin's checks and build. Run from apps/cao-shelf/hermes/
# (or with make -f / -C from anywhere).
#
#   make check         all of: check-ui, bundle-drift
#   make check-ui      typecheck, lint, unit tests with the floors, build and the bundle guard (make ui-deps once)
#   make bundle-drift  the committed inputs hash is current, and a rebuild leaves desktop/ unchanged (CI)
#   make build-ui      build desktop/plugin.js      make ui-deps   npm ci in ui/

SHELL := /bin/bash
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
HASHER := $(abspath $(HERE)../kiro-crew/ui/scripts/inputs_hash.py)

.PHONY: help check check-ui bundle-drift build-ui ui-deps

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
