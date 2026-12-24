# One place for the checks CI runs. `make help` lists the targets.
PY ?= .venv/bin/python
PIP ?= .venv/bin/pip

.PHONY: help install test lint secret-scan wa-test wa-install check lock

help: ## list targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/'

install: ## create .venv with the locked runtime pins plus dev tools
	python3 -m venv .venv
	$(PIP) install -r requirements.lock.txt -r requirements-dev.txt

test: ## Python test suite
	PYTHONPATH=. $(PY) -m pytest -q tests

lint: ## ruff correctness gate (F = pyflakes, B = bugbear)
	$(PY) -m ruff check --select F,B influencer_hub dashboard tests tools deploy

secret-scan: ## scan git-tracked files for credential shapes
	$(PY) tools/secret_scan.py

wa-install: ## install wa_hub Node dependencies from the lockfile
	cd wa_hub && npm ci --no-audit --no-fund

wa-test: ## WhatsApp hub tests, plus the saved-views JS test
	cd wa_hub && npm test
	cd tests && node --test test_channel_manager_saved_views.js

check: lint secret-scan test wa-test ## everything CI runs locally

lock: ## regenerate requirements.lock.txt from requirements.txt
	rm -rf .lock-venv && python3 -m venv .lock-venv
	.lock-venv/bin/pip install -q --upgrade pip
	.lock-venv/bin/pip install -q -r requirements.txt
	{ printf '# Exact runtime pins generated from requirements.txt (Python 3.11, Linux).\n# Regenerate: make lock\n'; .lock-venv/bin/pip freeze | grep -v '^pip==\|^setuptools==\|^wheel=='; } > requirements.lock.txt
	rm -rf .lock-venv
