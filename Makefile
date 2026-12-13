# ZenP2P harness. Fill in the targets marked TODO. Keep the others as they are: our grading calls them.
# Settings come from the environment (see .env.example).

.PHONY: setup migrate erp erp-reset run replay eval test

INVOICES ?= data/invoices/dev
OUT ?= out/decisions.jsonl

setup:      ## TODO: create a virtual environment and install everything (your code + requirements-tools.txt)
	@echo "TODO: make setup" && exit 1

migrate:    ## TODO: create your trace tables on an empty database
	@echo "TODO: make migrate" && exit 1

erp:        ## start the mock ERP on port 8100 (CHAOS=0.1 make erp for chaos mode)
	python -m mock_erp

erp-reset:  ## clear actions and the call log in the running ERP, reload the seed data
	curl -s -X POST http://127.0.0.1:8100/_admin/reset && echo

run:        ## TODO: process every invoice in $(INVOICES) and write one decision line each to $(OUT)
	@echo "TODO: make run INVOICES=$(INVOICES) OUT=$(OUT)" && exit 1

replay:     ## TODO: replay $(INVOICE) from run $(RUN): print the decision line, then {"model_calls": n, "erp_calls": n}
	@echo "TODO: make replay RUN=$(RUN) INVOICE=$(INVOICE)" && exit 1

eval:       ## run the dev invoices and score them
	$(MAKE) run INVOICES=data/invoices/dev OUT=out/dev.jsonl
	python eval/score.py --decisions out/dev.jsonl --labels data/labels/dev.csv --erp-url $${ERP_URL:-http://127.0.0.1:8100}

test:       ## TODO: run your unit and integration tests (no API key needed)
	@echo "TODO: make test" && exit 1
