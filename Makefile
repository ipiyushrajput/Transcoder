SHELL := /bin/bash
# Day-to-day commands for the Inhouse Transcoder. Deployment: deploy/prereqs-ubuntu.sh then
# deploy/install.sh (see docs/PRODUCTION_DEPLOYMENT.md).
#
# Ubuntu 22.04's python3 is 3.10: make install PYTHON=python3.12
PYTHON ?= python3
BACKEND := transcoder/backend
FRONTEND := transcoder/frontend
PY := $(BACKEND)/.venv/bin/python
PORT ?= 8020

.PHONY: help venv install dev backend frontend build serve test test-backend test-frontend \
        lint lint-backend lint-frontend migrate migrate-status clean

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
	  awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

venv: ## Create the backend virtualenv
	$(PYTHON) -m venv $(BACKEND)/.venv
	$(PY) -m pip install --upgrade pip

install: venv ## Install backend and frontend dependencies
	$(PY) -m pip install -r $(BACKEND)/requirements.txt -r $(BACKEND)/requirements-dev.txt
	cd $(FRONTEND) && npm install

dev: ## Backend (Flask, reload) and Vite together: http://localhost:5173/transcoder/
	@trap 'kill 0' EXIT; \
	$(MAKE) backend & \
	$(MAKE) frontend & \
	wait

backend: ## Run the backend for development on :$(PORT)
	cd $(BACKEND) && TRANSCODER_PORT=$(PORT) .venv/bin/python app.py

frontend: ## Run the Vite dev server (proxies /transcoder/api to the backend)
	cd $(FRONTEND) && TRANSCODER_PORT=$(PORT) npm run dev

build: ## Build the frontend bundle for /transcoder/
	cd $(FRONTEND) && npm run build

serve: build ## Production-like: gunicorn + the built bundle on http://localhost:8090/transcoder/
	@trap 'kill 0' EXIT; \
	(cd $(BACKEND) && .venv/bin/gunicorn -c gunicorn.conf.py wsgi:app) & \
	(cd $(FRONTEND) && TRANSCODER_PORT=$(PORT) npx vite preview) & \
	wait

test: test-backend test-frontend ## Run every test

test-backend: ## Backend tests (offline: sqlite, no FFmpeg needed)
	cd $(BACKEND) && .venv/bin/python -m pytest -q

test-frontend: ## Frontend tests (Vitest)
	cd $(FRONTEND) && npx vitest run

lint: lint-backend lint-frontend ## Linters and type checks

lint-backend: ## ruff
	cd $(BACKEND) && .venv/bin/ruff check --select E9,F63,F7,F82,F401 .

lint-frontend: ## eslint + tsc
	cd $(FRONTEND) && npm run lint && npx tsc --noEmit

migrate: ## Apply database migrations (uses backend/.env)
	cd $(BACKEND) && .venv/bin/python -m migrations upgrade

migrate-status: ## Show the database revision against this build's
	cd $(BACKEND) && .venv/bin/python -m migrations status

clean: ## Remove build output and caches
	rm -rf $(FRONTEND)/dist $(BACKEND)/.pytest_cache $(BACKEND)/var
	find $(BACKEND) -name __pycache__ -type d -prune -exec rm -rf {} +
