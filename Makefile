# rainbird-bridge — see CLAUDE.md before running anything that touches the controller.
.DEFAULT_GOAL := help
VENV := .venv
PY   := $(VENV)/bin/python
PIP  := $(VENV)/bin/pip

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-15s %s\n", $$1, $$2}'

$(VENV):
	python3 -m venv $(VENV)

setup: $(VENV)  ## Create the venv and install dependencies
	$(PIP) install -q --upgrade pip
	$(PIP) install -q -e ".[dev]"
	@echo "ready — copy .env.example to .env and fill it in"

test:  ## Unit tests — no controller, broker or network
	$(PY) -m pytest -q tests/

lint:  ## Lint
	$(VENV)/bin/ruff check src tests tools

check:  ## RULE 0 scan — site values in tracked files
	@bash tools/check-secrets.sh

preview:  ## Serve the site against a fake controller and screenshot it into preview/ (no controller traffic)
	$(PY) tools/preview.py

DEPLOY := $(HOME)/.local/lib/rainbird-bridge
STATE  := $(HOME)/.local/state/rainbird-bridge

deploy: lint test check  ## Ship origin/main to the deploy tree and restart. Never serves a working copy.
	@test -d $(DEPLOY)/.git || { echo "no deploy tree — run 'make install-service' first"; exit 1; }
	@git fetch --quiet origin
	@git diff --quiet HEAD && [ "$$(git rev-parse HEAD)" = "$$(git rev-parse origin/main)" ] \
	  || { echo "checkout is dirty or not at origin/main: the tests ran on something else"; exit 1; }
	git -C $(DEPLOY) fetch --quiet origin
	git -C $(DEPLOY) reset --hard --quiet origin/main
	$(DEPLOY)/.venv/bin/pip install -q $(DEPLOY)
	install -Dm644 deploy/rainbird-bridge.service $(HOME)/.config/systemd/user/rainbird-bridge.service
	systemctl --user daemon-reload
	deploy/restart-and-verify.sh $(STATE)
	@echo "deployed $$(git -C $(DEPLOY) rev-parse --short HEAD) — service up and answering"

install-service:  ## First-time setup: clone the deploy tree, install the unit, start it
	mkdir -p -m 700 $(STATE)
	test -d $(DEPLOY)/.git || git clone --quiet "$$(git remote get-url origin)" $(DEPLOY)
	python3 -m venv $(DEPLOY)/.venv
	$(DEPLOY)/.venv/bin/pip install -q --upgrade pip
	$(DEPLOY)/.venv/bin/pip install -q $(DEPLOY)
	@test -f $(DEPLOY)/.env || { echo "copy .env to $(DEPLOY)/.env (chmod 600) first"; exit 1; }
	install -Dm644 deploy/rainbird-bridge.service $(HOME)/.config/systemd/user/rainbird-bridge.service
	systemctl --user daemon-reload
	systemctl --user enable rainbird-bridge.service
	deploy/restart-and-verify.sh $(STATE)

service-status:  ## Is the service up, what is deployed, and what has it logged?
	@systemctl --user --no-pager status rainbird-bridge.service | head -8
	@echo "deployed: $$(git -C $(DEPLOY) rev-parse --short HEAD 2>/dev/null) | working tree: $$(git rev-parse --short HEAD)"
	@tail -5 $(STATE)/rainbird-bridge.log 2>/dev/null || true

.PHONY: help setup test lint check preview deploy install-service service-status
