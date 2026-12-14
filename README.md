# ZenP2P invoice harness

The harness extracts invoice fields with a model and checks them against the
vendor, purchase order, goods receipts, and invoice history from the mock ERP.
It writes one JSONL decision per invoice and records the evidence in PostgreSQL.
An approval queues human review. The harness has no payment-release tool.

## Set up

Use Python 3.11 or newer, Make, and a native PostgreSQL 16 installation. Create
a PostgreSQL database and login role for the harness. The role needs permission
to create tables in that database. Use a separate database for tests or other
disposable runs.

```sh
make setup
test -e .env || cp .env.example .env
# Fill in .env with your PostgreSQL URL and provider settings.
make migrate
```

Set `DATABASE_URL`, `LLM_API_KEY`, and `LLM_MODEL` in the environment or local
`.env`. The process environment takes precedence. For a different model or
endpoint, set both INR price variables listed in [.env.example](.env.example).
Keep credentials out of Git and shared artifacts.

With `gpt-6-luna` on the default OpenAI endpoint, the harness defaults to
₹10 input and ₹50 output per million tokens. This estimate uses Standard
short-context pricing at an illustrative ₹100 per USD and ignores cached-input
discounts. It defaults to `LLM_REASONING_EFFORT=none` and
`LLM_TEMPERATURE=0`. A live Responses probe accepted those settings together.
When using a custom reasoning effort other than `none`, leave
`LLM_TEMPERATURE` blank. [OpenAI pricing](https://developers.openai.com/api/docs/pricing?offer=add-linebreak) ·
[Model parameter compatibility](https://developers.openai.com/api/docs/guides/latest-model#migration-quickstart)

Start the mock ERP in another terminal. Use a separate state file for this run.

```sh
mkdir -p out
ERP_STATE=out/erp-dev.db make erp
```

The default server URL is `http://127.0.0.1:8100`. If that port is in use, start
the ERP with `ERP_PORT=8101` and export `ERP_URL=http://127.0.0.1:8101` in the
terminal where you run the harness and public tests.

## Run and inspect

```sh
mkdir -p out/worked-example
cp data/invoices/dev/INV-0042.txt out/worked-example/
make run INVOICES=out/worked-example OUT=out/worked-example.jsonl
```

The invoice ID comes from the file name. Each decision reports its reason,
matched records, ERP action IDs, trace run ID, model usage and status. An
invoice-level failure produces a decision row even when other invoices finish.
See the [decision schema](contract/decision.schema.json) and
[reason codes](contract/reason_codes.md).

Replay the worked example using the `run_id` from its decision row.

```sh
make -s replay RUN=replace-with-run-id INVOICE=INV-0042
```

The first line is the reproduced decision. The second reports the model and ERP
call counts, both zero for replay. Replay checks recorded model and ERP
responses, reconstructs the decision, and verifies its action receipts.
Use the same rule revision and PostgreSQL database that produced the decision.

To resume, rerun with the same invoice contents, ERP URL, PostgreSQL database
and `RUN_NAMESPACE`. Keep the original ERP state. Completed invoices are read
from their checkpoints. Retrying a pending action uses its original key and
payload.

## Test and score

Set `ZENP2P_TEST_DATABASE_URL` to a dedicated local PostgreSQL test database
and run `make test`. The integration tests create their own database schema,
mock ERP and scripted model. Pytest reports a skip when the test database is
unavailable. The harness tests need no provider credentials.

In the terminal configured for your disposable ERP, clear the example's state
and start an independent eval.

```sh
make erp-reset
make eval
DECISIONS=out/dev.jsonl .venv/bin/python -m pytest -q -rs tests/public
```

`make eval` runs and scores the full dev set and writes `out/dev.jsonl`. Keep
the same ERP and database available for the public tests because they inspect
actions and replay.

On the configured ERP, `make erp-reset` clears the action log and idempotency
records, reloads the seed data and advances the harness's checkpoint scope.
Use it only on a disposable instance that you own. Copy the previous decisions
and score output to separate files before running again.
For a chaos run, start a separate ERP with fresh state and
`CHAOS=0.1 CHAOS_SEED=7`, then point the harness and tests at that server.

The scorer weighs a wrong approval as three errors. Read the reported score,
wrong approvals, duplicates, payment releases and action mismatches. The
scorer can exit successfully with poor results.

## Run and resume the 1,000-invoice batch

Generate the inputs with `.venv/bin/python data/bulk/generate.py`. Start an
isolated ERP with `ERP_STATE=out/erp-bulk.db CHAOS=0.1 CHAOS_SEED=7 RATE_LIMIT=20 make erp`.
Use an unused ERP state file and point the harness at that instance.

```sh
export WORKERS=14 MODEL_REQUESTS_PER_MINUTE=48 ERP_REQUESTS_PER_SECOND=19
make run INVOICES=data/bulk/invoices OUT=out/bulk.jsonl
```

Press Ctrl+C around the midpoint. Let the active invoices finish and run
the same command again with the same database, ERP and namespace. PostgreSQL
keeps the original run ID and completed work available for the resumed export.

The [saved benchmark](evidence/bulk-benchmark.json) ran with 14 workers, 10%
chaos and a 20 requests/sec ERP limit. It resumed from 514 saved decisions and
completed all 1,000 in 21m 01s. Peak dispatch rates were 48 model requests per
minute and 19 ERP requests per second. Restart repeated zero completed work.
All 39 post-commit timeouts recovered the original action ID, and the ERP
recorded zero duplicate actions or payment releases.

## Architecture

- [Model adapter](harness/model.py) validates extracted fields.
- [Matching](harness/matching.py) applies the ordered checks. [Policy](harness/policy.py)
  turns the result into allowed actions.
- [ERP tools](harness/erp.py) validate calls and bound retries.
- [PostgreSQL store](harness/store.py) keeps traces, write intents and decisions.

See the [ADR](docs/adr.md) and [production notes](docs/production-notes.md).

## Validation status

The [saved dev decisions](evidence/dev-decisions.jsonl) and
[scorer output](evidence/dev-eval.txt) come from the second of two clean-checkout
evaluations on Python 3.14 and native PostgreSQL 16. Each used a fresh database
schema and ERP state. Both runs used Luna at temperature zero with reasoning
disabled and resumed from their own checkpoints after interruption.

Both runs scored 117 of 120 (97.5%) and agreed on every decision and reason.
Each averaged one model call, 923 tokens and an estimated ₹0.015 per invoice.
The scorer found zero wrong approvals, duplicate actions, payment releases or
ERP action mismatches. The three scorer disagreements are holds on invoices
containing embedded action instructions.

All 53 harness tests and all 12 public tests passed. Twenty sampled invoices
from each run replayed with identical decision rows and zero model or ERP calls.
