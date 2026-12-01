# spec 001 T-005 — one-command test run + git hook install.

VENV := .venv-dev
PY   := $(VENV)/bin/python

.PHONY: test hooks install-capture-closure

$(VENV)/bin/activate: requirements-dev.txt
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q -r requirements-dev.txt
	touch $(VENV)/bin/activate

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
