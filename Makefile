# spec 001 T-005 — one-command test run + git hook install.

VENV := .venv-dev
PY   := $(VENV)/bin/python

.PHONY: start test hooks install-capture-closure

.env:
	cp .env.example .env

$(VENV)/bin/activate: requirements-dev.txt
	[ -x $(VENV)/bin/python ] || python3 -m venv $(VENV)
	$(VENV)/bin/pip install --no-cache-dir -q -r requirements-dev.txt
	touch $(VENV)/bin/activate

start: .env $(VENV)/bin/activate
	$(PY) bin/ob-demo.py ./sample-vault "hybrid search" --mode rrf
	$(PY) -m unittest discover -s tests -v
	$(VENV)/bin/pytest -q tests/test_soft_delete_roots.py

test: $(VENV)/bin/activate
	$(PY) -m unittest discover -s tests -v

# core.hooksPath (local) overrides the user-global hooks dir, so .githooks/
# pre-commit chains to the global gitleaks hook — never lose that scan.
hooks:
	git config core.hooksPath .githooks
	@echo "hooks installed: pre-commit -> global gitleaks chain, pre-push -> make test"

install-capture-closure: $(VENV)/bin/activate
	mkdir -p "$(HOME)/.local/bin"
	ln -sfn "$(CURDIR)/bin/ob-capture-closure" "$(HOME)/.local/bin/ob-capture-closure"
	ln -sfn "$(CURDIR)/bin/ob-capture-closure-guard" "$(HOME)/.local/bin/ob-capture-closure-guard"
	@echo "capture closure installed: ob-capture-closure, ob-capture-closure-guard"
