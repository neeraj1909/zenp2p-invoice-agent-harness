# ZenP2P harness entry points used by the grader.
# Settings come from the environment (see .env.example).

.PHONY: setup migrate erp erp-reset run replay eval test

INVOICES ?= data/invoices/dev
OUT ?= out/decisions.jsonl
PYTHON ?= python3
VENV_PYTHON := .venv/bin/python
ERP_URL_COMMAND = $(VENV_PYTHON) -c 'from harness.config import load_settings; print(load_settings().erp_url)'

export PATH := $(abspath .venv/bin):$(PATH)
export INVOICES OUT RUN INVOICE

setup:      ## create a virtual environment and install dependencies
	$(PYTHON) -m venv .venv
	$(VENV_PYTHON) -m pip install -r requirements-tools.txt -r requirements-harness.txt

migrate:    ## apply the harness migrations
	@$(VENV_PYTHON) -m harness.cli migrate

erp:        ## start the mock ERP on port 8100 (CHAOS=0.1 make erp for chaos mode)
	python -m mock_erp

erp-reset:  ## clear actions and the call log in the running ERP, reload the seed data
	@$(VENV_PYTHON) -m harness.cli reset-scope

run:        ## process every invoice in INVOICES and write one decision line each to OUT
	@$(VENV_PYTHON) -m harness.cli run --invoices "$$INVOICES" --out "$$OUT"

replay:     ## replay INVOICE from RUN and print its decision and live call counts
	@$(VENV_PYTHON) -m harness.cli replay --run "$$RUN" --invoice "$$INVOICE"

eval:       ## run the dev invoices and score them
	$(MAKE) run INVOICES=data/invoices/dev OUT=out/dev.jsonl
	@erp_url=$$($(ERP_URL_COMMAND)) && \
		python eval/score.py --decisions out/dev.jsonl --labels data/labels/dev.csv --erp-url "$$erp_url"

test:       ## run unit and integration tests without an API key
	$(VENV_PYTHON) -m pytest -q tests --ignore=tests/public
